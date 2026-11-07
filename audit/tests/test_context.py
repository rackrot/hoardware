from audit.context import ActorContext, actor, use_actor


def make(name: str) -> ActorContext:
    return ActorContext(1, name, None, "", "web", False)


def test_default_actor_is_system() -> None:
    ctx = actor()

    assert ctx == ActorContext(None, "system", None, "", "system", False)


def test_use_actor_nests_and_restores() -> None:
    outer, inner = make("outer"), make("inner")

    with use_actor(outer):
        assert actor() is outer
        with use_actor(inner):
            assert actor() is inner
        assert actor() is outer

    assert actor().source == "system"


def test_use_actor_restores_after_exception() -> None:
    try:
        with use_actor(make("boom")):
            raise RuntimeError
    except RuntimeError:
        pass

    assert actor().source == "system"
