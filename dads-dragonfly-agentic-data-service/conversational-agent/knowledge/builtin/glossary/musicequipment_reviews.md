# Music equipment reviews dataset
kind: fact
domain: dataset:idx_musicequipment_reviews

idx_musicequipment_reviews indexes review:* JSON documents of Amazon Musical
Instruments reviews, with fields reviewText, summary, overall rating, and the vote
counts helpful_0 and helpful_1. build_search_index.py derives that schema from the
stored documents, and add_embeddings.py adds a 768-dimension $.embedding vector that
the index exposes as embedding.
