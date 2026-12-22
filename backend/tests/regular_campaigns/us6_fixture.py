def saved_catalog(src):
    profile = src.profiles["twn-d1"]
    profile["proposal_catalog"] = {
        "fields": {
            "close": {"dataset": "pv1", "type": "MATRIX", "coverage": 0.9, "pyramids": ["TOP"], "permitted": True},
            "open": {"dataset": "pv1", "type": "MATRIX", "coverage": 0.8, "pyramids": ["TOP"], "permitted": True},
            "news_vec": {"dataset": "news1", "type": "VECTOR", "coverage": 0.4, "permitted": True},
            "zero_field": {"dataset": "news1", "type": "MATRIX", "coverage": 0, "permitted": True},
            "unknown_field": {"dataset": "news1", "type": "MATRIX", "coverage": None, "permitted": True},
            "private_field": {"dataset": "private", "type": "MATRIX", "coverage": 0.9, "permitted": False},
        },
        "operators": ["rank(x)", "ts_mean(x, d)", "vec_avg(x)", "subtract(x,y)"],
    }
    profile["fields"] = list(dict.fromkeys([*profile["fields"], *profile["proposal_catalog"]["fields"]]))
    return profile
