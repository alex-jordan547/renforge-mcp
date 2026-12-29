"""Exercise the bridge's ``explain`` handler against fake syntax trees.

Nodes are built from ``type(<Ren'Py class name>, (), {})`` so the bridge's
class-name dispatch sees the same names the engine produces.
"""

from __future__ import annotations

import types

import pytest
from bridge_harness import _node, _screen, _script_node, _set_screens, _set_script


def _rows(reply):
    """The (kind, depth, text) of each statement row in an explain reply."""
    return [(row["kind"], row["depth"], row["text"]) for row in reply["statements"]]


# --- selector validation -------------------------------------------------


def test_explain_rejects_more_than_one_selector(running_bridge):
    reply = running_bridge.client.explain(label="start", screen="rf_hub")

    assert reply == {"ok": False, "error": "pass at most one of label, screen, id, source, search"}


def test_explain_rejects_non_string_selector(running_bridge):
    reply = running_bridge.client.explain(label=5)

    assert reply["ok"] is False
    assert "label must be a string" in reply["error"]


def test_explain_unknown_label_and_screen_are_errors(running_bridge):
    _set_script(running_bridge, {})
    _set_screens(running_bridge, {})

    assert running_bridge.client.explain(label="nope") == {"ok": False, "error": "unknown label"}
    assert running_bridge.client.explain(screen="nope") == {"ok": False, "error": "unknown screen"}


def test_explain_rejects_a_query_or_variables_of_the_wrong_type(running_bridge):
    _set_script(running_bridge, {})
    _set_screens(running_bridge, {})
    request = running_bridge.client.request

    assert request("explain", {"query": 5}) == {"ok": False, "error": "query must be a string"}
    for variables in ("score", {"score": 1}):
        assert request("explain", {"variables": variables}) == {
            "ok": False, "error": "variables must be a list of names"}
    assert request("explain", {"variables": []}) == {"ok": False, "error": "variables must not be empty"}


# --- index ---------------------------------------------------------------


def test_index_sorts_labels_filters_private_names_and_reports_files(running_bridge):
    game_dir = running_bridge.project_root / "game"
    game_dir.mkdir()
    (game_dir / "script.rpy").write_text("label start:\n", encoding="utf-8")
    _set_script(running_bridge, {
        "start": _script_node("Label", "game/script.rpy", 10),
        "zeta": _script_node("Label", "game/a.rpy", 3),
        "beta": _script_node("Label", "game/script.rpy", 2),
        "_hidden": _script_node("Label", "game/script.rpy", 1),
        "gone": _node("Image"),
    })
    _set_screens(running_bridge, {
        ("rf_hub", None): _screen(("game/screens.rpy", 4)),
        ("choice", "d"): _screen(("game/screens.rpy", 1), parameters=None),
        ("_internal", None): _screen(("game/screens.rpy", 2)),
    })
    running_bridge.renpy.config.layers = ["master"]
    running_bridge.renpy.config.top_layers = ["overlay"]
    running_bridge.renpy.get_screen = lambda name, layer=None: (
        object() if name == "rf_hub" and layer == "overlay" else None
    )

    reply = running_bridge.client.explain()

    assert reply["ok"] is True
    assert reply["truncated"] is False
    assert (reply["label_total"], reply["screen_total"]) == (3, 2)
    assert [(item["name"], item["file"], item["line"]) for item in reply["labels"]] == [
        ("zeta", "game/a.rpy", 3),
        ("beta", "game/script.rpy", 2),
        ("start", "game/script.rpy", 10),
    ]
    assert [(item["name"], item["variant"], item["file"], item["shown_on"]) for item in reply["screens"]] == [
        ("choice", "d", "game/screens.rpy", []),
        ("rf_hub", None, "game/screens.rpy", ["overlay"]),
    ]
    assert reply["screens"][0]["parameters"] is None
    assert reply["files"] == {"total": 3, "on_disk": 1}

    filtered = running_bridge.client.explain(query="HUB")
    assert [item["name"] for item in filtered["screens"]] == ["rf_hub"]
    assert filtered["labels"] == [] and filtered["query"] == "HUB"


def test_index_is_bounded_by_limit_and_flags_truncation(running_bridge):
    labels = {
        "label_%04d" % number: _script_node("Label", "game/big.rpy", number + 1)
        for number in range(250)
    }
    _set_script(running_bridge, labels)
    _set_screens(running_bridge, {})

    reply = running_bridge.client.explain()

    assert reply["truncated"] is True
    assert reply["label_total"] == 250
    assert len(reply["labels"]) == 200
    assert reply["labels"][0]["line"] == 1
    assert len(running_bridge.client.explain(limit=5)["labels"]) == 5
    # A limit that is not a number falls back to the default; a large one lists all.
    many = running_bridge.client.request("explain", {"limit": "many"})
    assert len(many["labels"]) == 200 and many["truncated"] is True
    assert len(running_bridge.client.explain(limit=5000)["labels"]) == 250


# --- label walk ----------------------------------------------------------


def _label_fixture():
    """A start label with a say, a menu, an if/elif/else and the statements after them."""
    f = "game/script.rpy"
    block = [
        _script_node("Say", f, 2, who="e", what="Hello."),
        _script_node("Menu", f, 3, items=[
            ("Open", "rf_gate", [_script_node("Jump", f, 5, target="rf_room_expr", expression=True)]),
            ("Wait", "True", [_script_node("Say", f, 7, who=None, what="Waiting.")]),
            ("Caption text", None, None),
        ]),
        _script_node("If", f, 8, entries=[
            ("x > 1", [_script_node("Say", f, 9, who=None, what="big")]),
            ("x > 0", [_script_node("Say", f, 10, who=None, what="small")]),
            (None, [_script_node("Say", f, 11, who=None, what="none")]),
        ]),
        _script_node("Translate", f, 12, block=[
            _script_node("Say", f, 13, who="e", what="Translated."),
            _script_node("EndTranslate", f, 14),
        ]),
        _script_node("Python", f, 15, code=types.SimpleNamespace(source="\nx = 1\ny = 2")),
        _script_node("Show", f, 16, imspec=(("host", "smiling"), None, None, None, None, None)),
        _script_node("Call", f, 17, label="sub", expression=True),
        _script_node("Label", f, 18, name="inner", block=[]),
        _script_node("Pass", f, 19),
        _script_node("Return", f, 20, expression=None),
    ]
    return _script_node("Label", f, 1, block=block)


def test_label_walk_flattens_translate_and_keeps_menu_and_if_structure(running_bridge):
    _set_script(running_bridge, {"start": _label_fixture()})

    reply = running_bridge.client.explain(label="start")

    assert reply["ok"] is True
    assert reply["label"] == "start"
    assert reply["file"] == "game/script.rpy"
    assert reply["line"] == 1
    assert reply["truncated"] is False
    assert _rows(reply) == [
        ("say", 0, "e: Hello."),
        ("menu", 0, ""),
        ("choice", 0, "Open if rf_gate"),
        ("jump", 1, "expression rf_room_expr"),
        ("choice", 0, "Wait"),
        ("say", 1, "Waiting."),
        ("caption", 0, "Caption text"),
        ("if", 0, "x > 1"),
        ("say", 1, "big"),
        ("elif", 0, "x > 0"),
        ("say", 1, "small"),
        ("else", 0, ""),
        ("say", 1, "none"),
        ("say", 0, "e: Translated."),
        ("python", 0, "x = 1"),
        ("show", 0, "host smiling"),
        ("call", 0, "expression sub"),
        ("label", 0, "inner"),
        ("return", 0, ""),
    ]
    choice = reply["statements"][2]
    assert choice["line"] == 3
    assert "file" not in choice  # same file as the label


@pytest.mark.parametrize(("limit", "expected"), [(3, 3), (0, 1)])
def test_label_walk_respects_limit(running_bridge, limit, expected):
    """A limit below one is clamped to one."""
    _set_script(running_bridge, {"start": _label_fixture()})

    reply = running_bridge.client.explain(label="start", limit=limit)

    assert len(reply["statements"]) == expected
    assert reply["truncated"] is True


def test_label_walk_shortens_long_text(running_bridge):
    long_line = "x" * 400
    block = [_script_node("Say", "game/script.rpy", 2, who=None, what=long_line)]
    _set_script(running_bridge, {"start": _script_node("Label", "game/script.rpy", 1, block=block)})

    reply = running_bridge.client.explain(label="start")

    text = reply["statements"][0]["text"]
    assert len(text) == 160
    assert text.endswith("...")


def test_label_walk_skips_a_broken_node_and_keeps_going(running_bridge):
    broken = _script_node("Menu", "game/script.rpy", 2, items=[("bad", None)])
    block = [broken, _script_node("Say", "game/script.rpy", 3, who=None, what="after")]
    _set_script(running_bridge, {"start": _script_node("Label", "game/script.rpy", 1, block=block)})

    reply = running_bridge.client.explain(label="start")

    assert ("say", 0, "after") in _rows(reply)


# --- screen walk ---------------------------------------------------------


def _screen_fixture():
    """An rf_hub screen tree with if/else, for, use, and a child whose name is a function."""
    f = "game/screens.rpy"
    door = _script_node("SLDisplayable", f, 6, name="textbutton", positional=["'Door'"],
                        keyword=[("action", 'Jump("rf_room")'), ("style", "x")], children=[], location=(f, 6))
    look = _script_node("SLDisplayable", f, 8, name="textbutton", positional=["'Look'"],
                        keyword=[("action", "NullAction()")], children=[], location=(f, 8))
    inner = _script_node("SLDisplayable", f, 10, name="text", positional=["str(i)"], keyword=[],
                         children=[], location=(f, 10))
    def frame_fn():
        return None

    frame = _script_node("SLDisplayable", f, 11, name=frame_fn, positional=[], keyword=[],
                         children=[])
    tail = _script_node("SLDisplayable", f, 12, name="text", positional=["'Inside'"], keyword=[],
                        children=[])
    return _node("SLScreen", children=[
        _script_node("SLIf", f, 5, entries=[
            ("rf_gate", _node("SLBlock", children=[door])),
            (None, _node("SLBlock", children=[look])),
        ]),
        _script_node("SLFor", f, 9, variable="i", expression="range(2)", children=[inner]),
        _script_node("SLUse", f, 13, target="rf_common", block=_node("SLBlock", children=[
            _script_node("SLDefault", f, 14, variable="z", expression="1"),
        ])),
        _script_node("SLPython", f, 15, code=types.SimpleNamespace(source="v = 1")),
        frame,
        _node("SLBlock", children=[tail]),
    ])


def test_screen_walk_covers_if_for_use_and_python(running_bridge):
    _set_screens(running_bridge, {
        ("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_screen_fixture()),
    })

    reply = running_bridge.client.explain(screen="rf_hub")

    assert reply["ok"] is True
    assert reply["screen"] == "rf_hub"
    assert reply["variant"] is None
    assert reply["file"] == "game/screens.rpy"
    assert reply["line"] == 4
    assert reply["truncated"] is False
    assert [(node["kind"], node["depth"], node["text"]) for node in reply["nodes"]] == [
        ("if", 0, "rf_gate"),
        ("textbutton", 1, "'Door' action Jump(\"rf_room\")"),
        ("else", 0, ""),
        ("textbutton", 1, "'Look' action NullAction()"),
        ("for", 0, "i in range(2)"),
        ("text", 1, "str(i)"),
        ("use", 0, "rf_common"),
        ("default", 1, "z = 1"),
        ("python", 0, "v = 1"),
        ("frame_fn", 0, ""),
        ("text", 0, "'Inside'"),
    ]


def test_python_defined_screen_has_no_nodes(running_bridge):
    _set_screens(running_bridge, {("py_screen", None): _screen(("game/screens.rpy", 30), ast=None)})

    reply = running_bridge.client.explain(screen="py_screen")

    assert reply["ok"] is True
    assert reply["nodes"] == []
    assert reply["reason"] == "screen defined in Python"


def test_screen_walk_respects_limit(running_bridge):
    _set_screens(running_bridge, {("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_screen_fixture())})

    reply = running_bridge.client.explain(screen="rf_hub", limit=2)

    assert len(reply["nodes"]) == 2
    assert reply["truncated"] is True


# --- control resolution --------------------------------------------------


def _control_fixture(running_bridge, *, widget, screens=None):
    """Resolve every control id to a door button around *widget*, with *screens* registered."""
    element = {"id": "door", "text": "Door", "screen": "rf_hub", "source": "game/screens.rpy:9"}
    focus = types.SimpleNamespace(widget=widget)
    running_bridge.globs["_renforge_resolve_ui_element"] = (
        lambda payload, action, *_args, **_kwargs: (focus, element, None)
    )
    _set_screens(running_bridge, screens or {})


def _rf_hub_ast():
    """An rf_hub screen whose door button sits in a for loop inside an if."""
    f = "game/screens.rpy"
    door = _script_node("SLDisplayable", f, 9, name="textbutton", positional=["'Door'"],
                        keyword=[("action", 'Jump("rf_room")')], children=[], location=(f, 9))
    loop = _script_node("SLFor", f, 8, variable="i", expression="range(10)", children=[door])
    return _node("SLScreen", children=[
        _script_node("SLIf", f, 6, entries=[
            ("rf_stage >= 3", _node("SLBlock", children=[loop])),
            (None, _node("SLBlock", children=[])),
        ]),
    ])


def test_explain_control_traces_the_statement_and_its_conditions(running_bridge):
    widget = types.SimpleNamespace(_main=types.SimpleNamespace(_location=("game/screens.rpy", 9)))
    _control_fixture(running_bridge, widget=widget,
                     screens={("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_rf_hub_ast())})

    reply = running_bridge.client.explain(id="door")

    assert reply == {
        "ok": True,
        "control": {"id": "door", "text": "Door", "screen": "rf_hub", "source": "game/screens.rpy:9"},
        "defined_in_screen": "rf_hub",
        "statement": {
            "kind": "textbutton",
            "file": "game/screens.rpy",
            "line": 9,
            "positional": ["'Door'"],
            "keywords": {"action": 'Jump("rf_room")'},
        },
        "conditions": ["if rf_stage >= 3", "for i in range(10)"],
    }


def test_explain_control_names_a_showif_condition_as_showif(running_bridge):
    f = "game/screens.rpy"
    door = _script_node("SLDisplayable", f, 7, name="textbutton", positional=["'Door'"],
                        keyword=[], children=[], location=(f, 7))
    ast = _node("SLScreen", children=[
        _script_node("SLShowIf", f, 6, entries=[("rf_open", _node("SLBlock", children=[door]))]),
    ])
    widget = types.SimpleNamespace(_main=types.SimpleNamespace(_location=(f, 7)))
    _control_fixture(running_bridge, widget=widget,
                     screens={("rf_hub", None): _screen((f, 4), ast=ast)})

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["showif rf_open"]


def test_explain_control_follows_use_into_the_used_screen(running_bridge):
    """Ren'Py keeps a used screen's tree apart from the `use` statement: the
    trace starts at the control's own screen and keeps the host's conditions."""
    f = "game/common.rpy"
    shared = _script_node("SLDisplayable", f, 2, name="textbutton", positional=["'Shared'"],
                          keyword=[], children=[], location=(f, 2))
    common = _screen((f, 1), ast=_node("SLScreen", children=[shared]))
    hub = _screen(("game/screens.rpy", 1), ast=_node("SLScreen", children=[
        _script_node("SLIf", "game/screens.rpy", 2, entries=[
            ("unlocked", _node("SLBlock", children=[
                _script_node("SLUse", "game/screens.rpy", 3, target="rf_common", block=None)])),
        ]),
    ]))
    widget = types.SimpleNamespace(_main=types.SimpleNamespace(_location=(f, 2)))
    # rf_common is registered first, so a search that ignored the host would find it there.
    _control_fixture(running_bridge, widget=widget,
                     screens={("rf_common", None): common, ("rf_hub", None): hub})
    running_bridge.renpy.store.unlocked = True

    reply = running_bridge.client.explain(id="door")

    assert reply["defined_in_screen"] == "rf_common"
    assert reply["statement"]["kind"] == "textbutton"
    assert reply["conditions"] == ["if unlocked", "use rf_common"]
    assert reply["values"] == {"unlocked": True}


def _use(target, line=2, f="game/screens.rpy"):
    """A plain `use target` with no inline block."""
    return _script_node("SLUse", f, line, target=target, block=None)


def _count_screen_lookups(running_bridge, monkeypatch):
    """Record every screen-by-name lookup the trace makes."""
    named = running_bridge.globs["_renforge_explain_screen_named"]
    calls = []

    def spy(name, *args, **kwargs):
        calls.append(name)
        return named(name, *args, **kwargs)

    monkeypatch.setitem(running_bridge.globs, "_renforge_explain_screen_named", spy)
    return calls


def test_explain_control_does_not_follow_a_use_cycle(running_bridge, monkeypatch):
    f = "game/screens.rpy"
    hub = _screen((f, 1), ast=_node("SLScreen", children=[_use("rf_hub"), _use("rf_side", 3)]))
    side = _screen((f, 5), ast=_node("SLScreen", children=[_use("rf_hub", 6)]))
    widget = types.SimpleNamespace(_location=("game/elsewhere.rpy", 1))
    _control_fixture(running_bridge, widget=widget, screens={("rf_hub", None): hub, ("rf_side", None): side})
    lookups = _count_screen_lookups(running_bridge, monkeypatch)

    reply = running_bridge.client.explain(id="door")

    assert reply["statement"] is None
    assert reply["reason"] == "location not found in screen definitions"
    # Each screen is looked up once: a cycle back into an open screen is not followed.
    assert sorted(lookups) == ["rf_hub", "rf_side"]


def test_a_stale_id_on_shared_use_chains_searches_each_screen_once(running_bridge, monkeypatch):
    """Fan-out 4, depth 9: 4**9 paths, but each screen is searched once per request."""
    f = "game/chain.rpy"
    screens = {}
    for level in range(9):
        name = "rf_hub" if level == 0 else "rf_level_%d" % level
        screens[(name, None)] = _screen((f, level * 10 + 1), ast=_node("SLScreen", children=[
            _use("rf_level_%d" % (level + 1), level * 10 + 2 + index, f) for index in range(4)]))
    screens[("rf_level_9", None)] = _screen((f, 99), ast=_node("SLScreen", children=[]))
    widget = types.SimpleNamespace(_location=("game/elsewhere.rpy", 1))
    _control_fixture(running_bridge, widget=widget, screens=screens)
    lookups = _count_screen_lookups(running_bridge, monkeypatch)

    reply = running_bridge.client.explain(id="door")

    assert reply["statement"] is None
    assert len(lookups) == 10


def test_a_parameter_of_a_middle_screen_is_not_read_from_the_store(running_bridge):
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'Row'"], keyword=[],
                          children=[], location=(f, 22))
    row = _screen((f, 21), ast=_node("SLScreen", children=[button]))
    panel = _screen((f, 11), parameters=types.SimpleNamespace(parameters={"ready": object()}),
                    ast=_node("SLScreen", children=[
                        _script_node("SLIf", f, 12, entries=[("ready and gold", _node("SLBlock", children=[
                            _use("rf_row", 13)]))])]))
    hub = _screen((f, 1), ast=_node("SLScreen", children=[_use("rf_panel")]))
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 22)),
                     screens={("rf_hub", None): hub, ("rf_panel", None): panel, ("rf_row", None): row})
    store = running_bridge.renpy.store
    store.ready, store.gold = False, 3

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["use rf_panel", "if ready and gold", "use rf_row"]
    assert reply["values"] == {"gold": 3}


def test_a_screen_used_on_two_branches_reports_both_paths(running_bridge):
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'Shared'"], keyword=[],
                          children=[], location=(f, 22))
    common = _screen((f, 21), ast=_node("SLScreen", children=[button]))
    hub = _screen((f, 1), ast=_node("SLScreen", children=[
        _script_node("SLIf", f, 2, entries=[
            ("rf_a", _node("SLBlock", children=[_use("rf_common", 3)])),
            (None, _node("SLBlock", children=[_use("rf_common", 5)])),
        ]),
    ]))
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 22)),
                     screens={("rf_hub", None): hub, ("rf_common", None): common})
    running_bridge.renpy.store.rf_a = False

    reply = running_bridge.client.explain(id="door")

    # Neither branch is claimed: the conditions are those both paths share.
    assert reply["conditions"] == []
    assert reply["paths"] == [["if rf_a", "use rf_common"], ["else", "use rf_common"]]
    assert reply["values"] == {"rf_a": False}
    assert "paths_truncated" not in reply


def _shared_button_screens(hub_children):
    """rf_hub with *hub_children*, and rf_common holding the traced button at screens.rpy:22."""
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'Shared'"], keyword=[],
                          children=[], location=(f, 22))
    return {("rf_hub", None): _screen((f, 1), ast=_node("SLScreen", children=hub_children)),
            ("rf_common", None): _screen((f, 21), ast=_node("SLScreen", children=[button]))}


def _if(condition, *children, line=2):
    """A screen `if condition:` holding *children*."""
    return _script_node("SLIf", "game/screens.rpy", line,
                        entries=[(condition, _node("SLBlock", children=list(children)))])


def test_past_the_path_cap_no_condition_is_claimed(running_bridge):
    """The first 8 paths share `if a`; a 9th, past the cap, does not take it."""
    first = _if("a", *[_if("k == %d" % number, _use("rf_common", 3 + number)) for number in range(8)])
    screens = _shared_button_screens([first, _if("not a", _use("rf_common", 12), line=11)])
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=("game/screens.rpy", 22)),
                     screens=screens)

    reply = running_bridge.client.explain(id="door")

    assert len(reply["paths"]) == 8 and reply["paths_truncated"] is True
    assert reply["conditions"] == []


def test_identical_use_paths_are_one_path(running_bridge):
    screens = _shared_button_screens([_use("rf_common", 2), _use("rf_common", 3)])
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=("game/screens.rpy", 22)),
                     screens=screens)

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["use rf_common"]
    assert "paths" not in reply


def test_a_conditional_mutual_use_finds_every_path(running_bridge):
    """rf_a and rf_b use each other only under conditions, which Ren'Py renders.
    A screen searched while a cycle into an open screen was cut must not be
    memoised, or the path through rf_b is lost and the false `if via_a` claimed."""
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'X'"], keyword=[],
                          children=[], location=(f, 22))
    screens = {
        ("rf_hub", None): _screen((f, 1), ast=_node("SLScreen", children=[
            _if("via_a", _use("rf_a", 3)), _if("via_b", _use("rf_b", 5), line=4)])),
        ("rf_a", None): _screen((f, 20), ast=_node("SLScreen", children=[
            _if("deep_a", _use("rf_b", 21), line=21), button])),
        ("rf_b", None): _screen((f, 30), ast=_node("SLScreen", children=[
            _if("back", _use("rf_a", 32), line=31)])),
    }
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 22)), screens=screens)
    store = running_bridge.renpy.store
    store.via_a, store.via_b, store.deep_a, store.back = False, True, False, True

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == []
    assert reply["paths"] == [["if via_a", "use rf_a"], ["if via_b", "use rf_b", "if back", "use rf_a"]]
    assert reply["values"] == {"via_a": False, "via_b": True, "back": True}


def test_a_dense_use_cycle_stops_at_the_search_budget(running_bridge, monkeypatch):
    """Twelve screens that each use every other under a condition: the paths
    are factorial in number, so the search stops at its budget and says so."""
    f = "game/mesh.rpy"
    names = ["rf_hub"] + ["rf_mesh_%02d" % number for number in range(1, 12)]
    button = _script_node("SLDisplayable", f, 999, name="textbutton", positional=["'X'"], keyword=[],
                          children=[], location=(f, 999))
    screens = {}
    for index, name in enumerate(names):
        children = [_if("go_%d" % other, _use(target, other + 2, f), line=other + 2)
                    for other, target in enumerate(names) if target != name]
        if name == names[-1]:
            children.append(button)
        screens[(name, None)] = _screen((f, index * 50 + 1), ast=_node("SLScreen", children=children))
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 999)), screens=screens)
    lookups = _count_screen_lookups(running_bridge, monkeypatch)

    reply = running_bridge.client.explain(id="door")

    assert reply["paths_truncated"] is True and reply["conditions"] == []
    assert len(lookups) <= running_bridge.globs["_RENFORGE_EXPLAIN_SEARCHES"] + 1


def test_explain_control_finds_a_statement_in_a_use_block(running_bridge):
    """The block of `use rf_common:` is the host's own content, transcluded into the used screen."""
    f = "game/common.rpy"
    shared = _script_node("SLDisplayable", f, 2, name="textbutton", positional=["'Shared'"],
                          keyword=[], children=[], location=(f, 2))
    ast = _node("SLScreen", children=[
        _script_node("SLUse", "game/screens.rpy", 3, target="rf_common",
                     block=_node("SLBlock", children=[shared])),
    ])
    widget = types.SimpleNamespace(_main=types.SimpleNamespace(_location=(f, 2)))
    _control_fixture(running_bridge, widget=widget,
                     screens={("rf_hub", None): _screen(("game/screens.rpy", 1), ast=ast)})

    reply = running_bridge.client.explain(id="door")

    assert reply["defined_in_screen"] == "rf_hub"
    assert reply["statement"]["kind"] == "textbutton"
    assert reply["conditions"] == ["use rf_common"]


def test_explain_control_built_in_python_has_no_statement(running_bridge):
    _control_fixture(running_bridge, widget=types.SimpleNamespace(), screens={})

    reply = running_bridge.client.explain(id="door")

    assert reply["ok"] is True
    assert reply["statement"] is None
    assert reply["reason"] == "built in Python; no screen-language location"
    assert reply["control"]["id"] == "door"


def test_explain_control_location_not_in_any_screen(running_bridge):
    widget = types.SimpleNamespace(_location=("game/elsewhere.rpy", 1))
    _control_fixture(running_bridge, widget=widget,
                     screens={("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_rf_hub_ast())})

    reply = running_bridge.client.explain(id="door")

    assert reply["ok"] is True
    assert reply["statement"] is None
    assert reply["reason"] == "location not found in screen definitions"


def test_explain_control_surfaces_resolver_errors(running_bridge):
    running_bridge.globs["_renforge_resolve_ui_element"] = (
        lambda payload, action, **_kwargs: (None, None, {"ok": False, "error": "no UI element matching None/'door'"})
    )

    reply = running_bridge.client.explain(id="door")

    assert reply == {"ok": False, "error": "no UI element matching None/'door'"}


def test_compiled_script_names_are_reported_as_source_names(running_bridge):
    block = [_script_node("Say", "game/script.rpyc", 2, who=None, what="hi")]
    label = _script_node("Label", "game/script.rpyc", 1, block=block)
    _set_script(running_bridge, {"start": label})

    reply = running_bridge.client.explain(label="start")

    assert reply["file"] == "game/script.rpy"
    assert "file" not in reply["statements"][0]


def test_explain_source_traces_a_file_line_from_observe(running_bridge):
    _set_screens(running_bridge, {("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_rf_hub_ast())})

    reply = running_bridge.client.explain(source="game/screens.rpy:9")

    assert reply["ok"] is True
    assert reply["source"] == "game/screens.rpy:9"
    assert reply["statement"]["keywords"] == {"action": 'Jump("rf_room")'}
    assert reply["conditions"] == ["if rf_stage >= 3", "for i in range(10)"]
    assert running_bridge.client.explain(source="nowhere")["ok"] is False
    assert running_bridge.client.explain(source="game/screens.rpy:99")["statement"] is None


def test_explain_text_collapses_whitespace(running_bridge):
    assert running_bridge.globs["_renforge_explain_text"]("A(\n    key='x',\n)") == "A( key='x', )"


def test_explain_search_finds_text_with_its_enclosing_label(running_bridge):
    f = "game/script.rpy"
    code = types.SimpleNamespace(source="if not scouted:\n    say('Scout the area first')")
    hello = _script_node("Say", f, 2, who=None, what="Hello.")
    python = _script_node("Python", f, 12, code=code)
    check = _script_node("If", f, 14, entries=[("scouted", [])])
    _set_script(running_bridge, {
        "start": _script_node("Label", f, 1, block=[hello]),
        "gate": _script_node("Label", f, 10, block=[python, check]),
    })
    # A top-level define after the labels is in none of them.
    after = _script_node("Define", f, 30, code=types.SimpleNamespace(source="scout_hint = 'Scout'"))
    running_bridge.renpy.game.script.all_stmts = [hello, python, check, after]

    reply = running_bridge.client.explain(search="SCOUT")

    assert reply["ok"] is True and reply["truncated"] is False
    assert [(m["kind"], m["line"], m["label"]) for m in reply["matches"]] == [
        ("python", 12, "gate"), ("if", 14, "gate"), ("python", 30, None)]
    assert running_bridge.client.explain(search=" ")["ok"] is False


def test_explain_source_returns_full_script_statement_text(running_bridge):
    f = "game/gate.rpy"
    code = types.SimpleNamespace(source="queue_scene(Scene(\n    needs=[Need('scouted')],\n))")
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = [_script_node("Python", f, 22, code=code)]
    _set_screens(running_bridge, {})

    reply = running_bridge.client.explain(source="game/gate.rpy:22")

    assert reply["statement"] is None
    assert reply["script"] == [{"kind": "Python", "text": code.source}]


def test_label_walk_reads_translate_say(running_bridge):
    f = "game/script.rpy"
    label = _script_node("Label", f, 1, block=[_script_node("TranslateSay", f, 2, who="mc", what="Hi.")])
    _set_script(running_bridge, {"start": label})
    reply = running_bridge.client.explain(label="start")
    assert [(s["kind"], s["text"]) for s in reply["statements"]] == [("say", "mc: Hi.")]


def test_explain_search_covers_screen_language(running_bridge):
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = []
    _set_screens(running_bridge, {("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_rf_hub_ast())})
    reply = running_bridge.client.explain(search='jump("rf_room")')
    assert [(m["kind"], m["line"], m["screen"]) for m in reply["matches"]] == [("screen", 9, "rf_hub")]
    assert [m["line"] for m in running_bridge.client.explain(search="rf_stage")["matches"]] == [6]


def test_a_label_without_a_block_falls_through_like_ren_py(running_bridge):
    """'label a:' with nothing under it runs on into the next label's block."""
    say = _script_node("Say", "game/list.rpy", 9, who="m", what="Next scene.")
    scenes = _script_node("Label", "game/list.rpy", 7, name="episode_list", block=[say], next=None)
    middle = _script_node("Label", "game/list.rpy", 5, name="extra_list", block=[], next=scenes)
    first = _script_node("Label", "game/list.rpy", 4, name="chapter_list", block=[], next=middle)
    _set_script(running_bridge, {"chapter_list": first})

    reply = running_bridge.client.explain(label="chapter_list")

    assert reply["falls_into"] == ["extra_list", "episode_list"]
    assert _rows(reply) == [("say", 0, "m: Next scene.")]


def test_imagemap_hotspots_show_their_clicked_action(running_bridge):
    hotspot = _script_node("SLDisplayable", "game/map.rpy", 67, name="hotspot",
                           positional=["(10, 20, 100, 200)"],
                           keyword=[("clicked", 'Jump("rf_hall")'), ("activate_sound", '"click.ogg"')],
                           children=[])
    text = running_bridge.globs["_renforge_explain_sl_text"](hotspot)
    assert 'clicked Jump("rf_hall")' in text and "activate_sound" not in text


def test_explain_source_on_a_menu_shows_what_each_choice_does(running_bridge):
    f = "game/script.rpy"
    effect = _script_node("Python", f, 44, code=types.SimpleNamespace(source="pal.trust += 10"))
    ending = _script_node("Jump", f, 48, target="rf_ending", expression=False)
    menu = _script_node("Menu", f, 42, items=[("Agree", "True", [effect]), ("Hesitate", "True", [ending])])
    running_bridge.renpy.game = types.SimpleNamespace(script=types.SimpleNamespace(namemap={}, all_stmts=[menu]))

    reply = running_bridge.client.explain(source="game/script.rpy:42")

    rows = [(row["kind"], row["depth"], row["text"]) for row in reply["script"][0]["statements"]]
    # Ordered: each effect follows its own choice.
    assert [row for row in rows if row[0] != "menu"] == [
        ("choice", 0, "Agree"),
        ("python", 1, "pal.trust += 10"),
        ("choice", 0, "Hesitate"),
        ("jump", 1, "rf_ending"),
    ]


def test_explain_snippet_shows_a_match_only_case_folding_finds(running_bridge):
    """``STRASSE`` finds ``Straße`` by casefold; the excerpt must include it."""
    snippet = running_bridge.globs["_renforge_explain_snippet"]
    text = "x" * 150 + " the Hauptstraße is closed " + "y" * 150

    excerpt = snippet(text, "STRASSE")
    assert "Hauptstraße" in excerpt
    assert len(excerpt) <= len("straße") + 120

    plain = snippet("a" * 100 + "Needle" + "b" * 100, "needle")
    assert plain == "a" * 60 + "Needle" + "b" * 60


def _chain(nodes):
    """Link *nodes* through ``next``, as Ren'Py links the statements of a file."""
    for node, after in zip(nodes, nodes[1:] + [None]):
        node.next = after
    return nodes


@pytest.mark.parametrize(("count", "truncated"), [(2000, False), (2001, True)])
def test_a_fall_through_cut_by_the_statement_cap_says_so(running_bridge, count, truncated):
    f = "game/long.rpy"
    says = _chain([_script_node("Say", f, line + 2, who=None, what="line") for line in range(count)])
    _set_script(running_bridge, {"rf_long": _script_node("Label", f, 1, name="rf_long", block=[], next=says[0])})

    reply = running_bridge.client.explain(label="rf_long", limit=2000)

    assert len(reply["statements"]) == 2000
    assert reply["truncated"] is truncated


def test_a_fall_through_cut_by_the_label_hop_cap_says_so(running_bridge):
    f = "game/chain.rpy"
    tail = _script_node("Label", f, 100, name="rf_tail", block=[_script_node("Say", f, 101, who=None, what="end")])
    labels = _chain([_script_node("Label", f, hop + 1, name="rf_hop_%02d" % hop, block=[]) for hop in range(60)]
                    + [tail])
    _set_script(running_bridge, {"rf_hop_00": labels[0]})

    reply = running_bridge.client.explain(label="rf_hop_00")

    assert reply["statements"] == [] and len(reply["falls_into"]) == 50
    assert reply["truncated"] is True


def test_explain_search_finds_a_while_condition(running_bridge):
    f = "game/loop.rpy"
    loop = _script_node("While", f, 3, condition="rf_keep_going", block=[])
    _set_script(running_bridge, {"rf_loop": _script_node("Label", f, 1, block=[loop])})
    running_bridge.renpy.game.script.all_stmts = [loop]
    _set_screens(running_bridge, {})

    reply = running_bridge.client.explain(search="rf_keep")

    assert [(m["kind"], m["line"], m["label"]) for m in reply["matches"]] == [("while", 3, "rf_loop")]


def test_explain_source_is_bounded_by_limit_and_says_when_it_cut(running_bridge):
    f = "game/shop.rpy"
    menu = _script_node("Menu", f, 42, items=[
        ("Buy", "True", [_script_node("Say", f, 43, who=None, what="Bought.")]),
        ("Leave", "True", [_script_node("Jump", f, 45, target="rf_street", expression=False)]),
    ])
    running_bridge.renpy.game = types.SimpleNamespace(script=types.SimpleNamespace(namemap={}, all_stmts=[menu]))
    _set_screens(running_bridge, {})

    cut = running_bridge.client.explain(source="game/shop.rpy:42", limit=2)
    whole = running_bridge.client.explain(source="game/shop.rpy:42")

    assert len(cut["script"][0]["statements"]) == 2 and cut["truncated"] is True
    assert len(whole["script"][0]["statements"]) == 5 and whole["truncated"] is False


def test_explain_control_with_no_widget_uses_its_recorded_source(running_bridge):
    """A clipped menu entry has a synthetic focus with no widget, but discovery recorded its button's source."""
    _control_fixture(running_bridge, widget=None,
                     screens={("rf_hub", None): _screen(("game/screens.rpy", 4), ast=_rf_hub_ast())})

    reply = running_bridge.client.explain(id="door")

    assert reply["statement"]["line"] == 9
    assert reply["conditions"] == ["if rf_stage >= 3", "for i in range(10)"]


def test_explain_control_with_no_widget_and_no_source_has_no_statement(running_bridge):
    _control_fixture(running_bridge, widget=None, screens={})
    running_bridge.globs["_renforge_resolve_ui_element"] = (
        lambda payload, action, **_kwargs: (types.SimpleNamespace(widget=None), {"id": "door", "source": None}, None)
    )

    reply = running_bridge.client.explain(id="door")

    assert reply["statement"] is None
    assert reply["reason"] == "built in Python; no screen-language location"


def test_explain_search_finds_a_screen_loop_header(running_bridge):
    f = "game/list.rpy"
    unpack = _script_node("SLPython", f, 2, code=types.SimpleNamespace(source="key, item = _sl2_i"))
    tuple_loop = _script_node("SLFor", f, 2, variable="_sl2_i", expression="rf_stock.items()", children=[unpack])
    single = _script_node("SLFor", f, 4, variable="rf_slot", expression="rf_slots", children=[])
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = []
    _set_screens(running_bridge, {("list", None): _screen((f, 1), ast=_node("SLScreen", children=[
        tuple_loop, single]))})

    assert [m["line"] for m in running_bridge.client.explain(search="item")["matches"]] == [2]
    assert [m["line"] for m in running_bridge.client.explain(search="rf_slot")["matches"]] == [4]
    assert running_bridge.client.explain(search="rf_stock")["matches"][0]["text"] == "key, item in rf_stock.items()"


def test_explain_control_traces_the_host_variant_the_game_shows(running_bridge):
    """Ren'Py shows the first variant in config.variants: the trace follows that one, not the default."""
    f = "game/screens.rpy"
    shared = _script_node("SLDisplayable", "game/common.rpy", 2, name="textbutton", positional=["'Shared'"],
                          keyword=[], children=[], location=("game/common.rpy", 2))
    common = _screen(("game/common.rpy", 1), ast=_node("SLScreen", children=[shared]))
    default_hub = _screen((f, 1), ast=_node("SLScreen", children=[]))
    touch_hub = _screen((f, 10), ast=_node("SLScreen", children=[_if("unlocked", _use("rf_common", 12), line=11)]))
    widget = types.SimpleNamespace(_main=types.SimpleNamespace(_location=("game/common.rpy", 2)))
    _control_fixture(running_bridge, widget=widget, screens={
        ("rf_common", None): common, ("rf_hub", None): default_hub, ("rf_hub", "touch"): touch_hub})
    running_bridge.renpy.config.variants = ["touch", None]
    running_bridge.renpy.store.unlocked = True

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["if unlocked", "use rf_common"]
    assert reply["values"] == {"unlocked": True}
    # A static screen lookup still lists the variant-less definition.
    assert running_bridge.client.explain(screen="rf_hub")["variant"] is None



def test_a_child_parameter_does_not_hide_the_hosts_store_read(running_bridge):
    """``if unlocked`` in the host reads the store even when the used screen has a parameter ``unlocked``."""
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'Row'"], keyword=[],
                          children=[], location=(f, 22))
    child = _screen((f, 21), parameters=types.SimpleNamespace(parameters={"unlocked": object()}),
                    ast=_node("SLScreen", children=[_if("unlocked and ready", button, line=23)]))
    hub = _screen((f, 1), ast=_node("SLScreen", children=[_if("unlocked", _use("rf_child", 3))]))
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 22)),
                     screens={("rf_hub", None): hub, ("rf_child", None): child})
    store = running_bridge.renpy.store
    store.unlocked, store.ready = True, 7

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["if unlocked", "use rf_child", "if unlocked and ready"]
    # The host's read of the store is reported; the child's parameter is not read from it.
    assert reply["values"] == {"unlocked": True, "ready": 7}


def test_a_truncated_search_keeps_its_one_path(running_bridge, monkeypatch):
    """One path found before the search budget ran out: it is listed and read, and not claimed."""
    screens = _shared_button_screens([_if("unlocked", _use("rf_common", 3)), _if("later", _use("rf_more", 5), line=4)])
    screens[("rf_more", None)] = _screen(("game/screens.rpy", 40), ast=_node("SLScreen", children=[]))
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=("game/screens.rpy", 22)),
                     screens=screens)
    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_EXPLAIN_SEARCHES", 2)
    running_bridge.renpy.store.unlocked = True

    reply = running_bridge.client.explain(id="door")

    assert reply["paths_truncated"] is True and reply["conditions"] == []
    assert reply["paths"] == [["if unlocked", "use rf_common"]]
    assert reply["values"] == {"unlocked": True}


@pytest.mark.parametrize("parameters,expected", [
    (types.SimpleNamespace(parameters={}), {"item": "store item"}),  # screen rf_panel(): its own scope
    (None, None),                                                     # screen rf_panel: the host's scope
])
def test_a_loop_name_is_bound_only_in_the_scope_it_runs_in(running_bridge, parameters, expected):
    """The host loops over `item`; rf_panel's `if item` reads the store unless it shares the host's scope."""
    f = "game/screens.rpy"
    button = _script_node("SLDisplayable", f, 22, name="textbutton", positional=["'Row'"], keyword=[],
                          children=[], location=(f, 22))
    panel = _screen((f, 20), parameters=parameters, ast=_node("SLScreen", children=[_if("item", button, line=21)]))
    loop = _script_node("SLFor", f, 2, variable="item", expression="items",
                        children=[_if("item", _use("rf_panel", 4), line=3)])
    _control_fixture(running_bridge, widget=types.SimpleNamespace(_location=(f, 22)),
                     screens={("rf_hub", None): _screen((f, 1), ast=_node("SLScreen", children=[loop])),
                              ("rf_panel", None): panel})
    running_bridge.renpy.store.item = "store item"

    reply = running_bridge.client.explain(id="door")

    assert reply["conditions"] == ["for item in items", "if item", "use rf_panel", "if item"]
    # The host's own `if item` is the loop's: never read from the store.
    assert reply.get("values") == expected
