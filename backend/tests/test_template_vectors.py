from app.generation.service import expand_templates


def test_vector_reducers_apply_independently_to_both_template_slots():
    fields = [
        {"id": "matrix_a", "type": "MATRIX"},
        {"id": "vector_b", "type": "VECTOR"},
    ]
    out = expand_templates(
        ["add({field}, {field2})"], ["matrix_a"], fields,
        ["vec_avg", "vec_max"], max_operators=4, multi_field=True,
        max_combos=20, field2_ids=["vector_b"],
    )
    assert "add(matrix_a, vec_avg(vector_b))" in out["expressions"]
    assert "add(matrix_a, vec_max(vector_b))" in out["expressions"]


def test_custom_unknown_field_is_not_assumed_to_be_vector():
    fields = [{"id": "matrix_a", "type": "MATRIX"}, {"id": "custom_x", "type": "MATRIX"}]
    out = expand_templates(
        ["add({field}, {field2})"], ["matrix_a"], fields,
        ["vec_avg", "vec_max"], max_operators=4, multi_field=True,
        max_combos=20, field2_ids=["custom_x"],
    )
    assert out["expressions"] == ["add(matrix_a, custom_x)"]



def test_combo_cap_counts_field_bindings_not_vector_fanout():
    fields = [
        {"id": "a1", "type": "VECTOR", "dataset_id": "A"},
        {"id": "a2", "type": "VECTOR", "dataset_id": "A"},
        {"id": "b1", "type": "VECTOR", "dataset_id": "B"},
        {"id": "b2", "type": "VECTOR", "dataset_id": "B"},
    ]
    out = expand_templates(
        ["add({field}, {field2})"], ["a1", "a2"], fields,
        ["vec_avg", "vec_max"], max_operators=4, multi_field=True,
        max_combos=2, field2_ids=["b1", "b2"], combination_strategy="balanced_rotation",
    )
    # Two field bindings * 2 reducers * 2 reducers = eight expressions. Old behavior stopped at
    # two expressions and therefore appeared to reuse only the first fields.
    assert out["report"]["binding_combinations"] == 2
    assert len(out["expressions"]) == 8
    assert out["report"]["unique_field"] == 2
    assert out["report"]["unique_field2"] == 2


def test_diverse_random_is_reproducible_and_avoids_slot_reuse_per_first_wave():
    fields = [
        {"id": f"a{i}", "type": "MATRIX", "dataset_id": "A"} for i in range(4)
    ] + [
        {"id": f"b{i}", "type": "MATRIX", "dataset_id": "B"} for i in range(4)
    ]
    kwargs = dict(max_operators=4, multi_field=True, max_combos=4, field2_ids=[f"b{i}" for i in range(4)],
                  combination_strategy="diverse_random", random_seed=17)
    one = expand_templates(["add({field}, {field2})"], [f"a{i}" for i in range(4)], fields, [], **kwargs)
    two = expand_templates(["add({field}, {field2})"], [f"a{i}" for i in range(4)], fields, [], **kwargs)
    assert one["expressions"] == two["expressions"]
    assert one["report"]["unique_field"] == 4
    assert one["report"]["unique_field2"] == 4
    assert len(set(one["expressions"])) == 4


def test_cross_dataset_strategy_prioritizes_cross_dataset_bindings():
    fields = [
        {"id": "a1", "type": "MATRIX", "dataset_id": "A"},
        {"id": "a2", "type": "MATRIX", "dataset_id": "A"},
        {"id": "b1", "type": "MATRIX", "dataset_id": "B"},
        {"id": "b2", "type": "MATRIX", "dataset_id": "B"},
    ]
    out = expand_templates(["add({field}, {field2})"], ["a1", "a2"], fields, [], max_operators=4,
        multi_field=True, max_combos=2, field2_ids=["b1", "b2"], combination_strategy="cross_dataset", random_seed=3)
    assert out["report"]["cross_dataset_bindings"] == 2
