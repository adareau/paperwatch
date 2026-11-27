"""
ml_scorer.py

Machine-learning score: predicts the probability that a paper gets selected,
from the papers previously viewed / selected.

Features = TF-IDF (title, summary, tags, authors) + sentence embeddings
(SPECTER2, cached in papers.embedding) + feed + keyword / author scores,
fed to a logistic regression.

- `paper_trainer` trains the model and saves it to MODEL_PATH
- `paper_analyzer` calls `score_papers()` on newly analyzed papers

Extra dependencies (in __venv__):
    pip install torch --index-url https://download.pytorch.org/whl/cpu
    pip install scikit-learn pandas joblib sentence-transformers
"""

# % IMPORTS

import html
import json
import re
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

# % SETTINGS

DIR = Path(__file__).parents[0]
MODEL_PATH = DIR / ".." / "db" / "ml_model.joblib"
EMBED_MODEL = "allenai/specter2_base"  # scientific-paper encoder
EMBED_MAX_TOKENS = 256

# % LOADING


def load_papers(db_con, where="1=1", params=()):
    df = pd.read_sql_query(
        f"""SELECT id, date_added, title, summary, author, feed_tags,
                   feed_display_name, keywords_score, authors_score,
                   followed_authors, viewed, selected, embedding
            FROM papers WHERE {where} ORDER BY date_added, id""",
        db_con,
        params=params,
        parse_dates=["date_added"],
    )
    df["clean_summary"] = df["summary"].map(clean_summary)
    df["authors_list"] = df["author"].map(_parse_json_list)
    df["n_followed"] = df["followed_authors"].map(lambda s: len(_parse_json_list(s)))
    for col in ["keywords_score", "authors_score"]:
        df[col] = df[col].fillna(0)
    return df


# % TEXT UTILS

_TAG = re.compile(r"<[^>]+>")
_APS_AUTHORS = re.compile(r"^\s*Author\(s\):.*?<br\s*/?>", re.S)
_ARXIV_HEAD = re.compile(r"^\s*arXiv:\S+\s+Announce Type:.*?Abstract:\s*", re.S)


def clean_summary(s):
    """remove feed boilerplate (APS author line / citation, arXiv header) and html"""
    s = s or ""
    s = _APS_AUTHORS.sub("", s)
    s = _ARXIV_HEAD.sub("", s)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"\s*\[[^\]]*\]\s*Published\s.*$", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_json_list(s):
    try:
        v = json.loads(s or "[]")
        return [x for x in v if isinstance(x, str) and x]
    except (ValueError, TypeError):
        return []


def _text(df):
    tags = df["feed_tags"].map(lambda s: " ".join(_parse_json_list(s)))
    # title twice -> more weight on title words
    return df["title"] + " . " + df["title"] + " . " + df["clean_summary"] + " " + tags


def _authors(df):
    # one token per author, e.g. "martin_zwierlein"
    return df["authors_list"].map(
        lambda lst: " ".join(re.sub(r"\W+", "_", a.strip().lower()) for a in lst)
    )


# % EMBEDDINGS


def ensure_embeddings(db_con, ids=None, log=print):
    """compute and store embeddings for papers that lack one (all papers if ids=None)"""
    req = "SELECT id, title, summary FROM papers WHERE embedding IS NULL"
    df = pd.read_sql_query(req, db_con)
    if ids is not None:
        df = df[df["id"].isin(set(ids))]
    if df.empty:
        return
    from sentence_transformers import SentenceTransformer  # heavy import

    log(f"embedding {len(df)} papers")
    model = SentenceTransformer(EMBED_MODEL, device="cpu")
    model.max_seq_length = EMBED_MAX_TOKENS
    sep = model.tokenizer.sep_token or " "
    texts = (df["title"] + sep + df["summary"].map(clean_summary)).tolist()
    chunk = 512  # commit regularly: an interrupted run keeps its progress
    for start in range(0, len(texts), chunk):
        vecs = model.encode(texts[start : start + chunk], normalize_embeddings=True)
        ids_chunk = df["id"].iloc[start : start + chunk].tolist()
        db_con.executemany(
            "UPDATE papers SET embedding = ? WHERE id = ?",
            [(v.astype(np.float16).tobytes(), i) for v, i in zip(vecs, ids_chunk)],
        )
        db_con.commit()
        log(f"embedded {min(start + chunk, len(texts))}/{len(texts)}")


def _embeddings(df):
    return np.vstack(
        [np.frombuffer(b, dtype=np.float16) for b in df["embedding"]]
    ).astype(np.float32)


# % MODEL


class Featurizer:
    """builds the feature matrix; `use` selects blocks: 'tfidf', 'emb' or both"""

    def __init__(self, use=("tfidf", "emb")):
        self.use = tuple(use)

    def fit(self, df):
        if "tfidf" in self.use:
            self.tfidf = TfidfVectorizer(
                ngram_range=(1, 2),
                min_df=2,
                max_df=0.5,
                sublinear_tf=True,
                stop_words="english",
                strip_accents="unicode",
                max_features=200_000,
            ).fit(_text(df))
            self.auth = TfidfVectorizer(
                token_pattern=r"\S+", min_df=2, sublinear_tf=True
            ).fit(_authors(df))
        self.feeds = sorted(df["feed_display_name"].unique())
        return self

    def transform(self, df):
        blocks = []
        if "tfidf" in self.use:
            blocks.append(self.tfidf.transform(_text(df)))
            blocks.append(0.5 * self.auth.transform(_authors(df)))
        if "emb" in self.use:
            blocks.append(sp.csr_matrix(_embeddings(df)))
        feed = np.array(
            [[f == x for x in self.feeds] for f in df["feed_display_name"]], float
        )
        scores = np.column_stack(
            [
                np.log1p(df["keywords_score"].clip(lower=0)),
                np.log1p(df["authors_score"].clip(lower=0)),
                (df["n_followed"] > 0).astype(float),
            ]
        )
        blocks.append(sp.csr_matrix(np.hstack([feed, scores]) * 0.5))
        return sp.hstack(blocks).tocsr()


def make_classifier(C):
    return LogisticRegression(
        C=C, class_weight="balanced", max_iter=5000, solver="liblinear"
    )


# % SCORING (called by paper_analyzer)


def score_papers(db_path, ids, log=print):
    """compute ml_score for papers `ids`; does nothing if no model was trained"""
    if not ids:
        return
    if not MODEL_PATH.exists():
        log(f"no model found at '{MODEL_PATH.resolve()}': run paper_trainer first")
        return
    import joblib

    bundle = joblib.load(MODEL_PATH)
    with sqlite3.connect(db_path) as db_con:
        ensure_embeddings(db_con, ids, log=log)
        placeholders = ",".join("?" * len(ids))
        df = load_papers(db_con, f"id IN ({placeholders})", tuple(ids))
        if df.empty:
            return
        X = bundle["featurizer"].transform(df)
        scores = bundle["clf"].predict_proba(X)[:, 1]
        db_con.executemany(
            "UPDATE papers SET ml_score = ? WHERE id = ?",
            [(float(s), int(i)) for s, i in zip(scores, df["id"])],
        )
    log(f"ml score computed for {len(df)} papers")
