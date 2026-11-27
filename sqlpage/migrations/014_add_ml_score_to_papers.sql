-- machine-learning score (see scripts/ml_scorer.py)
-- embedding : float16 vector cache (set to NULL to recompute, e.g. if the embedding model changes)
-- ml_score  : predicted probability that the paper gets selected
alter table papers
add embedding blob;

alter table papers
add ml_score real;
