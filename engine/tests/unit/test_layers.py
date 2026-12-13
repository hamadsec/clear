from clear.layers import Actor, assign_layer


def test_fr_11_1_layer_assigned_by_code() -> None:
    owner = Actor("owner", "owner")
    assert assign_layer(locked=True, actor=owner) == ("locked", "lock toggle")
    assert assign_layer(locked=False, actor=owner) == ("own", "captured by the owner")


def test_fr_11_5_unknown_origin_fails_closed() -> None:
    assert assign_layer(locked=False, actor=Actor("client", "x")) == (
        "external",
        "origin is not the owner",
    )
    assert assign_layer(locked=False, actor=Actor("service", "x"))[0] == "external"


def test_locked_wins_over_actor() -> None:
    assert assign_layer(locked=True, actor=Actor("client", "x"))[0] == "locked"


def test_fr_11_1_import_layer_is_the_owners_choice() -> None:
    from clear.layers import layer_for_import

    assert layer_for_import("own") == ("own", "imported; the owner chose own for the batch")
    assert layer_for_import("external") == (
        "external",
        "imported; the owner chose external for the batch",
    )
