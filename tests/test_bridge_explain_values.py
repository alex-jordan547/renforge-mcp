"""Bridge tests for explain: condition values, store value reads, and search.

Script and screen nodes are built from ``type(<Ren'Py class name>, (), {})``
so the bridge's class-name dispatch sees the names the engine produces.
"""

from __future__ import annotations

import json
import os
import types
import warnings

from bridge_harness import (
    _node,
    _screen,
    _script_node,
    _set_screens,
    _set_script,
)


# --- values: raw conditions, not the shortened entry text ------------------


def _screen_with_if(condition, keyword=()):
    """A map screen whose button holds one `if condition` block setting *keyword* properties."""
    f = "game/map.rpy"
    block = _node("SLBlock", children=[], keyword=list(keyword))
    button = _script_node("SLDisplayable", f, 3, name="button", positional=[], keyword=[], location=(f, 3),
                          children=[_script_node("SLIf", f, 4, entries=[(condition, block)], location=(f, 4))])
    return _screen((f, 1), ast=_node("SLScreen", children=[button]))


def test_a_screen_if_that_sets_properties_still_reports_its_values(running_bridge):
    running_bridge.renpy.store.map_locked = False
    _set_screens(running_bridge, {("map", None): _screen_with_if(
        "not map_locked", keyword=[("action", "Function(go)")])})

    reply = running_bridge.client.explain(screen="map")

    assert reply["nodes"][1]["text"] == "not map_locked : action Function(go)"
    assert reply["values"] == {"map_locked": False}
    assert not [key for key in reply if key.startswith("_")]


def test_a_condition_longer_than_the_entry_text_still_reports_its_values(running_bridge):
    store = running_bridge.renpy.store
    store.points = 5
    flags = ["flag_number_%02d" % number for number in range(12)]
    for name in flags:
        setattr(store, name, True)
    condition = "points > 3 and " + " and ".join(flags)
    assert len(condition) > 160
    _set_screens(running_bridge, {("map", None): _screen_with_if(condition)})

    reply = running_bridge.client.explain(screen="map")

    assert reply["nodes"][1]["text"].endswith("...")
    assert reply["values"]["points"] == 5
    assert reply["values"]["flag_number_11"] is True


def test_a_screen_loop_variable_is_not_read_from_the_store(running_bridge):
    f = "game/list.rpy"
    store = running_bridge.renpy.store
    store.item, store.key, store.quota = "stale", "stale", 2
    check = _script_node("SLIf", f, 3, entries=[("item.count > quota and key", _node("SLBlock", children=[]))])
    loop = _script_node("SLFor", f, 2, variable="(key, item)", expression="stock.items()", children=[check])
    _set_screens(running_bridge, {("list", None): _screen((f, 1), ast=_node("SLScreen", children=[loop]))})

    assert running_bridge.client.explain(screen="list")["values"] == {"quota": 2}


def test_explain_source_on_a_script_if_reports_its_values(running_bridge):
    f = "game/a.rpy"
    running_bridge.renpy.store.points = 5
    say = _script_node("Say", f, 4, who=None, what="Enough points.")
    check = _script_node("If", f, 3, entries=[("points > 3", [say])])
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = [check]
    _set_screens(running_bridge, {})

    reply = running_bridge.client.explain(source="game/a.rpy:3")

    assert reply["script"][0]["kind"] == "If"
    assert reply["values"] == {"points": 5}
    assert not [key for key in reply if key.startswith("_")]


def test_menu_choice_conditions_report_their_values(running_bridge):
    f = "game/shop.rpy"
    running_bridge.renpy.store.gold = 12
    menu = _script_node("Menu", f, 2, items=[
        ("Pay", "gold >= 10", [_script_node("Say", f, 3, who=None, what="Paid.")]),
        ("Leave", "True", [_script_node("Say", f, 5, who=None, what="Left.")]),
    ])
    _set_script(running_bridge, {"shop": _script_node("Label", f, 1, block=[menu])})

    reply = running_bridge.client.explain(label="shop")

    assert ("choice", "Pay if gold >= 10") in [(row["kind"], row["text"]) for row in reply["statements"]]
    assert reply["values"] == {"gold": 12}


# --- names bound inside a condition ----------------------------------------


def test_names_a_comprehension_or_lambda_binds_are_not_condition_variables(running_bridge):
    names = running_bridge.globs["_renforge_explain_condition_names"]

    assert set(names("any(q.done for q in quests)")) == {"quests"}
    assert set(names("filter(lambda x: x.ok, items)")) == {"items"}
    assert set(names("[k for k in table if k] and {v: w for v, w in pairs}")) == {"table", "pairs"}
    # Only the comprehension's own x is bound; the outer x is a store variable.
    assert set(names("x > 0 and any(x for x in xs)")) == {"x", "xs"}
    # The first iterable is read in the enclosing scope.
    assert set(names("[row for row in row]")) == {"row"}


def test_a_stale_store_name_is_not_reported_for_a_comprehension_variable(running_bridge):
    store = running_bridge.renpy.store
    store.q, store.quests = types.SimpleNamespace(done=True), []
    values = running_bridge.globs["_renforge_explain_condition_values"](
        {"_conditions": ["any(q.done for q in quests)"]})

    assert values == {"quests": []}


# --- variables is its own request -------------------------------------------


def test_variables_with_another_selector_is_refused(running_bridge):
    _set_script(running_bridge, {})

    reply = running_bridge.client.explain(label="nope", variables=["score"])

    assert reply["ok"] is False
    assert "variables" in reply["error"] and "label" in reply["error"]
    assert running_bridge.client.explain(search="x", variables=["score"])["ok"] is False
    assert running_bridge.client.explain(query="x", variables=["score"])["ok"] is False


def test_more_than_a_hundred_variables_says_it_was_cut(running_bridge):
    names = ["score"] + ["missing_%03d" % number for number in range(120)]

    reply = running_bridge.client.explain(variables=names)

    assert reply["ok"] is True
    assert len(reply["variables"]) == 100 and reply["variables"]["score"] == {"value": 7}
    assert reply["truncated"] is True
    assert running_bridge.client.explain(variables=["score"])["truncated"] is False


# --- explain(variables) reads ----------------------------------------------


def test_a_class_default_of_none_is_a_value_not_a_missing_field(running_bridge):
    class Hero:
        partner = None

    running_bridge.renpy.store.hero = Hero()

    got = running_bridge.client.explain(variables=["hero.partner", "hero.rival"])["variables"]

    assert got["hero.partner"] == {"value": None}
    assert got["hero.rival"] == {"error": "no field rival"}


def test_a_long_container_is_not_copied_in_full_to_list_its_first_entries(running_bridge):
    taken = []

    class Log(list):
        def __iter__(self):
            for item in list.__iter__(self):
                taken.append(item)
                yield item

    running_bridge.renpy.store.log = Log(range(5000))

    running_bridge.renpy.store.plain = list(range(5000))

    got = running_bridge.client.explain(variables=["log", "plain"])["variables"]

    # A game's own list class shows its type; its entries are read through list itself.
    assert got["log"] == {"value": {"type": "Log", "entries": list(range(40))}, "size": 5000, "truncated": True}
    assert taken == []
    assert got["plain"] == {"value": list(range(40)), "size": 5000, "truncated": True}


# --- search ----------------------------------------------------------------


def _button(line, label, children=()):
    """A textbutton *label* at *line* of game/menu.rpy, with *children*."""
    f = "game/menu.rpy"
    return _script_node("SLDisplayable", f, line, name="textbutton", positional=["'%s'" % label],
                        keyword=[("action", "Return()")], children=list(children), location=(f, line))


def test_screen_search_lists_matches_in_document_order_and_keeps_the_first(running_bridge):
    f = "game/menu.rpy"
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = []
    nested = _script_node("SLIf", f, 3, entries=[("ready", _node("SLBlock", children=[_button(4, "Go on")]))])
    ast = _node("SLScreen", children=[_button(1, "Go east"), _button(2, "Go west", [nested]), _button(5, "Go home")])
    _set_screens(running_bridge, {("menu", None): _screen((f, 1), ast=ast)})

    every = running_bridge.client.explain(search="'go")
    first = running_bridge.client.explain(search="'go", limit=2)

    assert [match["line"] for match in every["matches"]] == [1, 2, 4, 5]
    assert [match["line"] for match in first["matches"]] == [1, 2] and first["truncated"] is True


def test_search_snippet_keeps_the_match_when_case_folding_changes_length(running_bridge):
    f = "game/script.rpy"
    say = _script_node("Say", f, 2, who=None, what="ß" * 80 + "TARGET")
    _set_script(running_bridge, {"start": _script_node("Label", f, 1, block=[say])})
    running_bridge.renpy.game.script.all_stmts = [say]
    _set_screens(running_bridge, {})

    [match] = running_bridge.client.explain(search="target")["matches"]

    assert "TARGET" in match["text"]


# --- variables never leave game data --------------------------------------


def test_a_variable_path_does_not_walk_through_a_module_or_a_private_field(running_bridge):
    """A play-only server must not read the process environment through renpy.os."""
    store = running_bridge.renpy.store
    store.engine = types.ModuleType("engine")  # as renpy, which imports os
    store.engine.os = os
    store.box = types.SimpleNamespace(_secret="s", shown=1, table={"_key": 2})
    store.env = os.environ

    got = running_bridge.client.explain(
        variables=["engine.os", "engine.os.environ._data", "box._secret", "env._data", "box.shown", "box.table._key"]
    )["variables"]

    assert got["engine.os"]["error"].startswith("not data")
    assert got["engine.os.environ._data"]["error"].startswith("not data")
    assert got["box._secret"] == {"error": "no field _secret"}
    assert got["env._data"] == {"error": "no field _data"}
    # Public fields and dict keys of store objects are still read.
    assert got["box.shown"] == {"value": 1}
    assert got["box.table._key"] == {"value": 2}


# --- every read is bounded and cycle-safe -----------------------------------


def test_a_large_list_nested_deep_is_cut_and_says_where(running_bridge):
    store = running_bridge.renpy.store
    store.deep = {"a": {"b": {"c": list(range(100000))}}}
    store.wide = {"a": [list(range(100))], "text": "w" * 5000}

    got = running_bridge.client.explain(variables=["deep", "wide", "score"])["variables"]

    assert got["deep"]["value"] == {"a": {"b": {"c": "<list: 100000 entries>"}}}
    assert got["deep"]["truncated"] is True and got["deep"]["cut"] == ["deep.a.b.c"]
    assert got["wide"]["value"]["a"][0] == list(range(40))
    assert len(got["wide"]["value"]["text"]) == 200 and got["wide"]["value"]["text"].endswith("...")
    assert set(got["wide"]["cut"]) == {"wide.a[0]", "wide.text"}
    assert got["score"] == {"value": 7}


def test_a_value_has_a_bounded_number_of_entries_in_all(running_bridge):
    running_bridge.renpy.store.grid = [[list(range(40)) for _ in range(40)] for _ in range(40)]

    got = running_bridge.client.explain(variables=["grid"])["variables"]["grid"]

    flat = [cell for row in got["value"] for column in row for cell in (column if isinstance(column, list) else [column])]
    assert "<...>" in flat and len(flat) < 1000
    assert got["truncated"] is True


def test_a_dict_that_contains_itself_is_read_without_failing_the_reply(running_bridge):
    loop = {}
    loop["self"] = {"x": loop}
    running_bridge.renpy.store.cyc = {"a": loop}

    got = running_bridge.client.explain(variables=["cyc", "score"])["variables"]

    assert got["cyc"] == {"value": {"a": {"self": {"x": "<cycle>"}}}}
    assert got["score"] == {"value": 7}


def test_two_objects_that_point_at_each_other_are_read(running_bridge):
    """Below the top level an object is `<type>`, so the loop never reaches `<cycle>`."""
    class Node:
        def __init__(self):
            self.links = []

    first, second = Node(), Node()
    first.links.append(second)
    second.links.append(first)
    store = running_bridge.renpy.store
    store.first, store.chain = first, {"first": first, "second": second}

    got = running_bridge.client.explain(variables=["first", "first.links", "chain", "score"])["variables"]

    assert got["first"] == {"value": {"type": "Node", "fields": {"links": ["<Node>"]}}}
    assert got["first.links"] == {"value": ["<Node>"]}
    assert got["chain"] == {"value": {"first": "<Node>", "second": "<Node>"}}
    assert got["score"] == {"value": 7}


def test_a_label_condition_on_a_deep_value_reports_it_was_cut(running_bridge):
    f = "game/a.rpy"
    store = running_bridge.renpy.store
    store.deep = {"a": {"b": {"c": list(range(100000))}}}
    store.points = 5
    check = _script_node("If", f, 2, entries=[("deep and points > 3", [_script_node("Pass", f, 3)])])
    _set_script(running_bridge, {"start": _script_node("Label", f, 1, block=[check])})

    reply = running_bridge.client.explain(label="start")

    assert reply["values"] == {"deep": {"a": {"b": {"c": "<list: 100000 entries>"}}}, "points": 5}
    assert reply["values_truncated"] == ["deep"]


# --- nothing the game defines runs --------------------------------------------


def test_reading_an_object_never_runs_its_getattr_or_getattribute(running_bridge):
    calls = []

    class Lazy:
        def __getattr__(self, name):
            calls.append(("getattr", name))
            raise KeyError(name)

    class Spy:
        def __init__(self):
            self.shown = 1

        def __getattribute__(self, name):
            calls.append(("getattribute", name))
            return object.__getattribute__(self, name)

    class Holder:
        default = Lazy()

    store = running_bridge.renpy.store
    store.holder, store.lazy, store.spy = Holder(), Lazy(), Spy()

    got = running_bridge.client.explain(
        variables=["holder.default", "lazy", "lazy.anything", "spy", "spy.shown", "score"])["variables"]

    assert calls == []
    assert got["holder.default"] == {"value": {"type": "Lazy", "fields": {}}}
    assert got["lazy.anything"] == {"error": "no field anything"}
    assert got["spy"] == {"value": {"type": "Spy", "fields": {"shown": 1}}}
    assert got["spy.shown"] == {"value": 1}
    assert got["score"] == {"value": 7}


def test_a_game_dict_class_is_read_without_its_own_methods(running_bridge):
    calls = []

    class Stats(dict):
        def items(self):
            calls.append("items")
            return dict.items(self)

        def __iter__(self):
            calls.append("iter")
            return dict.__iter__(self)

        def __len__(self):
            calls.append("len")
            return dict.__len__(self)

        def __contains__(self, key):
            calls.append("contains")
            return dict.__contains__(self, key)

        def __getitem__(self, key):
            calls.append("getitem")
            return dict.__getitem__(self, key)

    running_bridge.renpy.store.stats = Stats(hp=3, _mp=2)

    got = running_bridge.client.explain(variables=["stats", "stats.hp", "stats._mp"])["variables"]

    assert calls == []
    assert got["stats"] == {"value": {"type": "Stats", "entries": {"hp": 3, "_mp": 2}}}
    assert got["stats.hp"] == {"value": 3}
    assert got["stats._mp"] == {"value": 2}


def test_a_dict_key_the_game_defines_is_shown_by_its_type(running_bridge):
    calls = []

    class Key:
        def __str__(self):
            calls.append("str")
            return "key"

        def __repr__(self):
            calls.append("repr")
            return "Key()"

    running_bridge.renpy.store.table = {Key(): 1, Key(): 2, "a": 3, 4: 5}

    got = running_bridge.client.explain(variables=["table"])["variables"]["table"]

    assert calls == []
    assert got == {"value": {"<Key>": 1, "<Key> (2)": 2, "a": 3, "4": 5}}


def test_a_path_step_never_compares_a_game_key_that_shares_a_hash(running_bridge):
    calls = []

    class Alias:
        def __hash__(self):
            return hash("hp")

        def __eq__(self, other):
            calls.append("eq")
            return False

    stats = {Alias(): 1}
    stats["hp"] = 2  # building the dict compares the two keys once
    calls.clear()
    running_bridge.renpy.store.stats = stats

    got = running_bridge.client.explain(variables=["stats.hp"])["variables"]

    assert got == {"stats.hp": {"value": 2}}
    assert calls == []


def test_one_name_that_cannot_be_read_leaves_the_others_intact(running_bridge, monkeypatch):
    read = running_bridge.globs["_renforge_explain_variable"]

    def flaky(path, *args):
        if path.startswith("boom"):
            raise KeyError(path)
        return read(path, *args)

    monkeypatch.setitem(running_bridge.globs, "_renforge_explain_variable", flaky)
    store = running_bridge.renpy.store
    store.points, store.boom = 5, 1
    f = "game/a.rpy"
    check = _script_node("If", f, 2, entries=[("boom and points > 3", [_script_node("Pass", f, 3)])])
    _set_script(running_bridge, {"start": _script_node("Label", f, 1, block=[check])})

    got = running_bridge.client.explain(variables=["boom", "score"])

    assert got["ok"] is True
    assert got["variables"] == {"boom": {"error": "not readable (KeyError)"}, "score": {"value": 7}}
    assert running_bridge.client.explain(label="start")["values"] == {"points": 5}


# --- types are compared by identity: no game metaclass runs -----------------


def _watched_metaclass(calls, base=type):
    """A metaclass whose ``__eq__`` and ``__hash__`` record the call and raise."""

    class Watched(base):
        def __eq__(cls, other):
            calls.append("eq")
            raise RuntimeError("metaclass __eq__ ran")

        def __hash__(cls):
            calls.append("hash")
            raise RuntimeError("metaclass __hash__ ran")

    return Watched


def test_a_class_with_a_game_metaclass_is_read_without_running_it(running_bridge):
    """As a value, as a container, and as a dict key, the type is never compared or hashed."""
    import enum

    calls = []
    Watched = _watched_metaclass(calls)
    Token = Watched("Token", (), {})
    Bag = Watched("Bag", (list,), {})

    class Colour(enum.Enum, metaclass=_watched_metaclass(calls, type(enum.Enum))):
        RED = 1

    token = Token()
    token.size = 3
    store = running_bridge.renpy.store
    store.token, store.bag, store.keyed, store.colour = token, Bag([1, 2]), {Token(): 1}, Colour.RED
    calls.clear()  # building the values above is the test's own doing

    got = running_bridge.client.explain(variables=["token", "bag", "keyed", "colour", "score"])["variables"]

    assert calls == []
    assert got["token"] == {"value": {"type": "Token", "fields": {"size": 3}}}
    assert got["bag"] == {"value": {"type": "Bag", "entries": [1, 2]}}
    assert got["keyed"] == {"value": {"<Token>": 1}}
    assert got["colour"] == {"value": "Colour.RED"}
    assert got["score"] == {"value": 7}


def test_an_enum_whose_instance_dict_is_a_game_dict_is_read_without_its_methods(running_bridge):
    import enum

    calls = []

    class Fields(dict):
        def __len__(self):
            calls.append("len")
            raise RuntimeError("dict subclass __len__ ran")

        def __bool__(self):
            calls.append("bool")
            raise RuntimeError("dict subclass __bool__ ran")

    class Mood(enum.Enum):
        CALM = 1

    Mood.CALM.__dict__ = Fields(Mood.CALM.__dict__)
    running_bridge.renpy.store.mood = Mood.CALM

    got = running_bridge.client.explain(variables=["mood"])["variables"]

    assert calls == []
    assert got["mood"] == {"value": "Mood.CALM"}


def test_a_long_dict_key_is_cut_like_a_value(running_bridge):
    running_bridge.renpy.store.notes = {"k" * 5000: 1, 10 ** 5000: 2}

    got = running_bridge.client.explain(variables=["notes", "score"])["variables"]

    keys = list(got["notes"]["value"])
    assert all(len(key) <= 200 for key in keys), [len(key) for key in keys]
    assert keys[0].startswith("kkk") and keys[0].endswith("...")
    assert got["notes"]["value"][keys[1]] == 2
    assert got["notes"]["truncated"] is True
    assert got["score"] == {"value": 7}


def test_a_huge_int_is_a_marker_not_a_failed_reply(running_bridge):
    store = running_bridge.renpy.store
    store.big, store.small = 10 ** 5000, 12

    got = running_bridge.client.explain(variables=["big", "small"])["variables"]

    assert got["big"]["value"] == "<int: %d bits>" % (10 ** 5000).bit_length()
    assert got["big"]["truncated"] is True
    assert got["small"] == {"value": 12}


def test_an_enum_name_is_read_without_comparing_a_game_key_that_shares_its_hash(running_bridge):
    import enum

    calls = []

    class Alias:
        def __hash__(self):
            return hash("_name_")

        def __eq__(self, other):
            calls.append("eq")
            return False

    class Mood(enum.Enum):
        CALM = 1

    fields = {Alias(): 0}
    fields.update(Mood.CALM.__dict__)  # building the dict compares the two keys once
    Mood.CALM.__dict__ = fields
    calls.clear()
    running_bridge.renpy.store.mood = Mood.CALM

    got = running_bridge.client.explain(variables=["mood"])["variables"]

    assert got["mood"] == {"value": "Mood.CALM"}
    assert calls == []


def test_dict_keys_cut_to_the_same_text_stay_within_the_cap_and_name_their_cut_path(running_bridge):
    long_list = list(range(50))
    running_bridge.renpy.store.notes = {"k" * 300 + "a": long_list, "k" * 300 + "b": long_list}

    got = running_bridge.client.explain(variables=["notes"])["variables"]["notes"]

    keys = list(got["value"])
    assert len(keys) == 2 and keys[1].endswith(" (2)")
    assert all(len(key) <= 200 for key in keys), [len(key) for key in keys]
    assert got["cut"] == ["notes.%s" % key for key in keys]


def _lowered_loop(f, line, target, expression, children):
    """A screen ``for`` with a tuple target as Ren'Py 8 parses it: a synthetic
    variable, and a leading statement that unpacks it into the real target."""
    unpack = _script_node("SLPython", f, line, code=types.SimpleNamespace(source="%s = _sl2_i" % target))
    return _script_node("SLFor", f, line, variable="_sl2_i", expression=expression, children=[unpack] + children)


def test_a_tuple_loop_target_is_read_back_from_the_unpacking_statement(running_bridge):
    f = "game/list.rpy"
    store = running_bridge.renpy.store
    store.item, store.key, store.quota = "stale", "stale", 2
    check = _script_node("SLIf", f, 3, entries=[("item.count > quota and key", _node("SLBlock", children=[]))])
    loop = _lowered_loop(f, 2, "key, (item)", "stock.items()", [check])
    _set_screens(running_bridge, {("list", None): _screen((f, 1), ast=_node("SLScreen", children=[loop]))})

    reply = running_bridge.client.explain(screen="list")

    assert [(node["kind"], node["depth"], node["text"]) for node in reply["nodes"]] == [
        ("for", 0, "key, (item) in stock.items()"),
        ("if", 1, "item.count > quota and key"),
    ]
    assert reply["values"] == {"quota": 2}


def test_a_control_in_a_tuple_loop_names_the_real_target(running_bridge):
    f = "game/list.rpy"
    store = running_bridge.renpy.store
    store.item, store.ready = "stale", True
    button = _script_node("SLDisplayable", f, 4, name="textbutton", positional=["key"], keyword=[],
                          children=[], location=(f, 4))
    check = _script_node("SLIf", f, 3, entries=[("item and ready", _node("SLBlock", children=[button]))])
    loop = _lowered_loop(f, 2, "key, item", "stock.items()", [check])
    _set_screens(running_bridge, {("list", None): _screen((f, 1), ast=_node("SLScreen", children=[loop]))})

    reply = running_bridge.client.explain(source="game/list.rpy:4")

    assert reply["conditions"] == ["for key, item in stock.items()", "if item and ready"]
    assert reply["values"] == {"ready": True}


def test_a_single_name_loop_keeps_a_leading_python_statement(running_bridge):
    f = "game/list.rpy"
    first = _script_node("SLPython", f, 3, code=types.SimpleNamespace(source="label_text = i"))
    loop = _script_node("SLFor", f, 2, variable="i", expression="items", children=[first])
    _set_screens(running_bridge, {("list", None): _screen((f, 1), ast=_node("SLScreen", children=[loop]))})

    reply = running_bridge.client.explain(screen="list")

    assert [(node["kind"], node["text"]) for node in reply["nodes"]] == [
        ("for", "i in items"), ("python", "label_text = i")]


# --- names a screen binds: parameters and defaults --------------------------


def _signature(*names):
    """Screen parameters as Ren'Py 8.3+ keeps them: a Signature keyed by name."""
    return types.SimpleNamespace(parameters={name: object() for name in names})


def test_screen_parameters_and_defaults_are_not_read_from_the_store(running_bridge):
    f = "game/panel.rpy"
    store = running_bridge.renpy.store
    store.ready, store.shown, store.gold = False, False, 4
    button = _script_node("SLDisplayable", f, 5, name="textbutton", positional=["'Go'"], keyword=[],
                          children=[], location=(f, 5))
    ast = _node("SLScreen", children=[
        _script_node("SLDefault", f, 2, variable="shown", expression="True"),
        _script_node("SLIf", f, 4, entries=[("ready and shown and gold", _node("SLBlock", children=[button]))]),
    ])
    _set_screens(running_bridge, {("panel", None): _screen((f, 1), ast=ast, parameters=_signature("ready"))})

    assert running_bridge.client.explain(screen="panel")["values"] == {"gold": 4}
    assert running_bridge.client.explain(source="game/panel.rpy:5")["values"] == {"gold": 4}


def test_legacy_screen_parameters_are_names_too(running_bridge):
    names = running_bridge.globs["_renforge_explain_parameter_names"]
    legacy = types.SimpleNamespace(parameters=[("ready", None), ("title", "''")], extrapos="args", extrakw="kw")

    assert names(legacy) == {"ready", "title", "args", "kw"}
    assert names(_signature("ready")) == {"ready"}
    assert names(None) == set()


def test_explain_writes_old_screen_parameters_as_source(running_bridge):
    """Ren'Py 8.1: ParameterInfo has no readable str()."""
    fmt = running_bridge.globs["_renforge_explain_parameters"]

    class ParameterInfo:
        def __init__(self):
            self.parameters = [("items", None), ("title", '""')]
            self.extrapos, self.extrakw = None, "properties"

    assert fmt(ParameterInfo()) == '(items, title="", **properties)'
    assert fmt(None) is None


# --- one byte budget for the whole reply -------------------------------------


def test_many_names_for_one_wide_value_stay_inside_the_reply_cap(running_bridge):
    """100 names for a grid of non-BMP strings would encode past the 64 MiB
    frame cap; the reply stops at its byte budget and says it was cut."""
    row = ["\U0001F600" * 200] * 40
    grid = [list(row) for _ in range(10)]
    store = running_bridge.renpy.store
    names = ["grid_%03d" % number for number in range(100)]
    for name in names:
        setattr(store, name, grid)

    reply = running_bridge.client.explain(variables=names)

    assert reply["ok"] is True and reply["truncated"] is True
    assert 0 < len(reply["variables"]) < 100
    assert list(reply["variables"]) == names[:len(reply["variables"])]


def test_condition_values_past_the_byte_budget_are_named_as_cut(running_bridge, monkeypatch):
    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_EXPLAIN_REPLY_BYTES", 200)
    f = "game/a.rpy"
    store = running_bridge.renpy.store
    store.first, store.second = "x" * 150, "y" * 150
    check = _script_node("If", f, 2, entries=[("first and second", [_script_node("Pass", f, 3)])])
    _set_script(running_bridge, {"start": _script_node("Label", f, 1, block=[check])})

    reply = running_bridge.client.explain(label="start")

    assert reply["values"] == {"first": "x" * 150}
    assert reply["values_truncated"] == ["second"]


def test_a_name_asked_for_twice_is_not_a_cut_reply(running_bridge):
    reply = running_bridge.client.explain(variables=["score", "score"])

    assert reply["variables"] == {"score": {"value": 7}} and reply["truncated"] is False


def test_names_a_screen_assigns_in_python_are_not_read_from_the_store(running_bridge):
    f = "game/panel.rpy"
    store = running_bridge.renpy.store
    store.total, store.label_text, store.gold = 0, "stale", 4
    ast = _node("SLScreen", children=[
        _script_node("SLPython", f, 2, code=types.SimpleNamespace(source="total = gold * 2")),
        _script_node("SLPython", f, 3, code=types.SimpleNamespace(source="label_text, _ = ('a', 1)\nif total:\n    pass")),
        _script_node("SLPython", f, 4, code=types.SimpleNamespace(source="not python (")),
        _script_node("SLIf", f, 5, entries=[("total > 3 and label_text and gold", _node("SLBlock", children=[]))]),
    ])
    _set_screens(running_bridge, {("panel", None): _screen((f, 1), ast=ast)})

    assert running_bridge.client.explain(screen="panel")["values"] == {"gold": 4}


def test_explain_reads_state_as_data_without_running_game_code(running_bridge):
    store = running_bridge.renpy.store

    class Planner:
        def __init__(self):
            self.day_count, self.phase, self._secret = 3, "Morning", "hidden"

        def is_late(self):
            raise AssertionError("explain must not call game code")

    Planner.viewed = False  # a class default the instance never set
    Planner.week = property(lambda self: (_ for _ in ()).throw(AssertionError("no code may run")))
    store.planner, store.trust_points, store.unlocked = Planner(), 12, {"garden"}
    store.advance_clock = lambda: None
    reply = running_bridge.client.explain(variables=["trust_points", "planner.day_count", "planner",
                                                     "advance_clock", "missing", "1bad"])
    got = reply["variables"]
    assert got["trust_points"] == {"value": 12}
    assert got["planner.day_count"] == {"value": 3}
    assert got["planner"]["value"]["fields"] == {"day_count": 3, "phase": "Morning"}
    assert "not data" in got["advance_clock"]["error"]
    assert got["missing"] == {"error": "not defined"}
    assert got["1bad"] == {"error": "not a variable name"}
    more = running_bridge.client.explain(variables=["planner.viewed", "planner.week"])["variables"]
    assert more["planner.viewed"] == {"value": False}
    assert more["planner.week"] == {"error": "no field week"}
    # A long dict lists its first entries and says so; any key reads by path.
    store.visits = {"stop_%02d" % n: n for n in range(60)}
    visits = running_bridge.client.explain(variables=["visits", "visits.stop_59"])["variables"]
    assert visits["visits"]["size"] == 60 and visits["visits"]["truncated"] is True
    assert len(visits["visits"]["value"]) < 60
    assert visits["visits.stop_59"] == {"value": 59}

    names = running_bridge.globs["_renforge_explain_condition_names"]
    assert set(names("if planner.day_count > 7 and not planner.is_late() and trust_points >= 10")) == {
        "planner.day_count", "trust_points"}
    assert names("persistent.hints_on and _pick_log") == ["persistent.hints_on", "_pick_log"]
    values = running_bridge.globs["_renforge_explain_condition_values"](
        {"conditions": ["if trust_points >= 10", "if event_ready('chat', 'plaza')"]})
    assert values == {"trust_points": 12}
    # A loop variable is the loop's own; an enum reads as its member.
    import enum

    class Day(enum.Enum):
        MONDAY = 1

    store.member, store.day = Planner(), Day.MONDAY
    # member.day_count is readable, so only the binding keeps it out.
    loop = running_bridge.globs["_renforge_explain_condition_values"]({
        "_bound": ["member"],
        "_conditions": ["member.day_count == 3", "day == Day.MONDAY"]})
    assert loop == {"day": "Day.MONDAY"}


# --- seventh review: cut text, duplicate names, identifiers, operand reads --


def test_a_script_statement_text_past_its_cap_says_it_was_cut(running_bridge):
    f = "game/long.rpy"
    long_code = _script_node("Python", f, 2, code=types.SimpleNamespace(source="x = 1\n" + "#" * 5000))
    short_code = _script_node("Python", f, 4, code=types.SimpleNamespace(source="y = 2"))
    _set_script(running_bridge, {})
    running_bridge.renpy.game.script.all_stmts = [long_code, short_code]
    _set_screens(running_bridge, {})

    cut = running_bridge.client.explain(source="game/long.rpy:2")["script"][0]
    whole = running_bridge.client.explain(source="game/long.rpy:4")["script"][0]

    assert cut["text_truncated"] is True and len(cut["text"]) == 4000
    assert whole["text"] == "y = 2" and "text_truncated" not in whole


def test_a_name_asked_for_twice_charges_the_reply_budget_once(running_bridge, monkeypatch):
    """`grid` fits once but not twice; its repeat must not cut `score`."""
    store = running_bridge.renpy.store
    store.grid = "g" * 100
    size = len(json.dumps({"value": "g" * 100}))
    monkeypatch.setitem(running_bridge.globs, "_RENFORGE_EXPLAIN_REPLY_BYTES", size + 20)

    reply = running_bridge.client.explain(variables=["grid", "grid", "score"])

    assert reply["variables"] == {"grid": {"value": "g" * 100}, "score": {"value": 7}}
    assert reply["truncated"] is False


def test_a_unicode_identifier_is_a_variable_name(running_bridge):
    store = running_bridge.renpy.store
    setattr(store, "café", 3)
    setattr(store, "hôtel", types.SimpleNamespace(prêt=True))

    got = running_bridge.client.explain(variables=["café", "hôtel.prêt", "café()", "café[0]", "hôtel..prêt"])

    assert got["variables"]["café"] == {"value": 3}
    assert got["variables"]["hôtel.prêt"] == {"value": True}
    for bad in ("café()", "café[0]", "hôtel..prêt"):
        assert got["variables"][bad] == {"error": "not a variable name"}
    values = running_bridge.globs["_renforge_explain_condition_values"]({"conditions": ["if café > 2"]})
    assert values == {"café": 3}
    # A unicode loop target is the loop's own.
    targets = running_bridge.globs["_renforge_explain_loop_targets"]("(clé, élément)")
    assert targets == {"clé", "élément"}


def test_a_condition_operand_is_read_as_an_attribute(running_bridge):
    """`if state.ready` reads the attribute; a dict key of the same name is not it."""

    class State(dict):
        pass

    state = State(ready=False)
    state.ready = True
    store = running_bridge.renpy.store
    store.state, store.flags = state, {"done": True}
    condition_values = running_bridge.globs["_renforge_explain_condition_values"]

    assert condition_values({"conditions": ["if state.ready"]}) == {"state.ready": True}
    # A plain dict has no attribute `done`: the condition reads no value.
    assert condition_values({"conditions": ["if flags.done"]}) == {}
    # variables=[...] still steps into dict keys.
    got = running_bridge.client.explain(variables=["flags.done", "state.ready"])["variables"]
    assert got == {"flags.done": {"value": True}, "state.ready": {"value": False}}


def test_condition_names_past_the_count_limit_are_named_as_cut(running_bridge):
    store = running_bridge.renpy.store
    names = ["flag_%02d" % number for number in range(42)]
    for name in names:
        setattr(store, name, True)
    cut = []
    values = running_bridge.globs["_renforge_explain_condition_values"](
        {"conditions": ["if " + " and ".join(names) + " and loop_item"], "_bound": ["loop_item"]}, cut)

    assert list(values) == names[:40]
    assert cut == names[40:]


def test_a_long_enum_name_is_cut_like_a_string(running_bridge):
    import enum

    Long = enum.Enum("Long", [("N" * 300, 1)])
    Short = enum.Enum("Day", [("MONDAY", 1)])
    store = running_bridge.renpy.store
    store.long_member, store.short_member = Long["N" * 300], Short.MONDAY

    got = running_bridge.client.explain(variables=["long_member", "short_member"])["variables"]

    assert got["long_member"]["value"] == ("Long." + "N" * 300)[:197] + "..."
    assert got["long_member"]["truncated"] is True
    assert got["short_member"] == {"value": "Day.MONDAY"}


def test_a_class_attribute_lookup_never_compares_a_game_key(running_bridge):
    """A class namespace key that shares the requested name's hash is never compared."""
    calls = []

    class Sneaky:
        def __hash__(self):
            return hash("level")

        def __eq__(self, other):
            calls.append("eq")
            return False

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a non-string class key
        Holder = type("Holder", (), {Sneaky(): 1, "level": 4})
    calls.clear()  # building the namespace compared the keys
    store = running_bridge.renpy.store
    store.holder = Holder()
    store.level = 9

    got = running_bridge.client.explain(variables=["holder.level", "level"])["variables"]

    assert calls == []
    assert got == {"holder.level": {"value": 4}, "level": {"value": 9}}
