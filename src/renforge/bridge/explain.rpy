init 1 python:
    # renforge_explain: where game content is defined and what it does, read
    # from the running game's loaded syntax trees.
    #
    # Not injected as a file of its own: launcher.bridge_payload() appends
    # this block to bridge.rpy's, so the bridge stays one injected artifact
    # with one manifest entry, one digest and one cleanup path. Init priority
    # 1 runs it after the bridge's `init python:` block (priority 0), whose
    # helpers it calls and whose _RENFORGE_HANDLERS table it adds "explain"
    # to. guard.py rewrites this block as it does the bridge's, so the imports
    # below are private names too.

    import builtins
    import json
    import os
    import types


    _RENFORGE_EXPLAIN_TEXT_CHARS = 160
    _RENFORGE_EXPLAIN_KEYWORDS = ("action", "clicked", "sensitive", "hovered", "unhovered", "selected", "alternate", "value", "id")


    def _renforge_explain_str(value):
        """Text of a syntax-tree value: empty for None, a string as it is, else ``str()``."""
        if value is None:
            return ""
        if isinstance(value, builtins.str):
            return value
        return builtins.str(value)


    def _renforge_explain_text(value):
        """One line of text for an entry: whitespace collapsed, cut to ``_RENFORGE_EXPLAIN_TEXT_CHARS``."""
        text = " ".join(_renforge_explain_str(value).split())
        if len(text) > _RENFORGE_EXPLAIN_TEXT_CHARS:
            text = text[:_RENFORGE_EXPLAIN_TEXT_CHARS - 3] + "..."
        return text


    def _renforge_explain_pysrc(code):
        """The source string of a compiled Python block, or None when it has none."""
        source = getattr(code, "source", None)
        if isinstance(source, builtins.str):
            return source
        return None


    def _renforge_explain_code_text(code):
        """The first non-blank line of a Python block's source, or an empty string."""
        source = _renforge_explain_pysrc(code)
        if source is None:
            return ""
        for line in source.splitlines():
            if line.strip():
                return line.strip()
        return ""


    def _renforge_explain_name(raw):
        """A screen or displayable name; a tuple name (``("say", "bubble")``) is joined with spaces."""
        if isinstance(raw, (builtins.list, builtins.tuple)):
            return " ".join(_renforge_explain_str(part) for part in raw)
        return _renforge_explain_str(raw)


    def _renforge_explain_branch(index, cond, first):
        """Kind and condition text for entry ``index`` of an if-chain."""
        if index > 0 and cond in (None, "True"):
            return "else", ""
        return (first if index == 0 else "elif"), _renforge_explain_str(cond)


    def _renforge_explain_choice_text(caption, condition):
        """A menu choice as written: ``caption if condition``, or the caption
        alone when the choice has no condition (Ren'Py stores ``"True"``)."""
        if condition in (None, "True"):
            return _renforge_explain_str(caption)
        return "%s if %s" % (_renforge_explain_str(caption), _renforge_explain_str(condition))


    def _renforge_explain_emit(state, depth, kind, loc, text):
        """Append one entry to a walk's ``state``, or mark it truncated once ``limit`` entries are in."""
        if len(state["entries"]) >= state["limit"]:
            state["truncated"] = True
            return
        where = loc or {}
        entry = {"depth": depth, "kind": kind, "line": where.get("line"), "text": _renforge_explain_text(text)}
        if where.get("file") != state.get("file"):
            # Entries name their file only when it differs from the result's own.
            entry["file"] = where.get("file")
        state["entries"].append(entry)


    def _renforge_explain_label_walk(block, depth, state):
        """Walk the statements of a script block; a node that cannot be read is skipped."""
        for node in block or ():
            if state["truncated"]:
                return
            try:
                _renforge_explain_label_node(node, depth, state)
            except Exception:
                continue


    def _renforge_explain_label_node(node, depth, state):
        """Emit one script statement and walk the blocks of a menu, ``if``, ``while`` or ``translate``."""
        kind = node.__class__.__name__
        loc = _renforge_explain_loc(node)
        emit = _renforge_explain_emit
        if kind in ("Say", "TranslateSay"):
            who = getattr(node, "who", None)
            what = getattr(node, "what", None)
            if who:
                text = "%s: %s" % (_renforge_explain_str(who), _renforge_explain_str(what))
            else:
                text = _renforge_explain_str(what)
            emit(state, depth, "say", loc, text)
        elif kind == "Menu":
            emit(state, depth, "menu", loc, "")
            for item in getattr(node, "items", None) or ():
                if state["truncated"]:
                    return
                caption, condition, block = item[0], item[1], item[2]
                if block is None:
                    emit(state, depth, "caption", loc, _renforge_explain_str(caption))
                    continue
                if condition not in (None, "True"):
                    _renforge_explain_note(state, condition=condition)
                emit(state, depth, "choice", loc, _renforge_explain_choice_text(caption, condition))
                _renforge_explain_label_walk(block, depth + 1, state)
        elif kind == "If":
            for index, entry in enumerate(getattr(node, "entries", None) or ()):
                branch, cond_text = _renforge_explain_branch(index, entry[0], "if")
                _renforge_explain_note(state, condition=cond_text)
                emit(state, depth, branch, loc, cond_text)
                _renforge_explain_label_walk(entry[1], depth + 1, state)
        elif kind == "While":
            _renforge_explain_note(state, condition=getattr(node, "condition", None))
            emit(state, depth, "while", loc, getattr(node, "condition", None))
            _renforge_explain_label_walk(getattr(node, "block", None), depth + 1, state)
        elif kind in ("Jump", "Call"):
            target = getattr(node, "label", None) if kind == "Call" else getattr(node, "target", None)
            prefix = "expression " if getattr(node, "expression", None) else ""
            emit(state, depth, kind.lower(), loc, prefix + _renforge_explain_str(target))
        elif kind == "Return":
            emit(state, depth, "return", loc, getattr(node, "expression", None))
        elif kind in ("Python", "EarlyPython"):
            emit(state, depth, "python", loc, _renforge_explain_code_text(getattr(node, "code", None)))
        elif kind in ("Show", "Scene", "Hide"):
            imspec = getattr(node, "imspec", None)
            name = ""
            if imspec and imspec[0]:
                name = " ".join(_renforge_explain_str(part) for part in imspec[0])
            emit(state, depth, kind.lower(), loc, name)
        elif kind == "Translate":
            _renforge_explain_label_walk(getattr(node, "block", None), depth, state)
        elif kind in ("EndTranslate", "Pass"):
            return
        elif kind == "UserStatement":
            emit(state, depth, "statement", loc, getattr(node, "line", None))
        elif kind == "Label":
            emit(state, depth, "label", loc, getattr(node, "name", None))
        else:
            emit(state, depth, kind, loc, "")


    def _renforge_explain_screens():
        """``(name, variant, screen)`` for every defined screen."""
        screen_module = getattr(getattr(renpy, "display", None), "screen", None)
        screens = getattr(screen_module, "screens", None)
        if screens is None:
            return []
        found = []
        for key, screen in screens.items():
            try:
                name, variant = key[0], key[1]
            except (TypeError, IndexError):
                continue
            found.append((_renforge_explain_name(name), variant, screen))
        return found


    def _renforge_explain_index_parameters(params):
        """A screen's parameters for the index, or None when there are none or
        they cannot be written out, so one screen never fails the index."""
        if not params:
            return None
        try:
            return _renforge_explain_parameters(params)
        except Exception:
            return None


    def _renforge_explain_sort_key(item):
        """Index order: file, then line, then name."""
        return (item.get("file") or "", item.get("line") or 0, item.get("name") or "")


    def _renforge_explain_index(query=None, limit=200):
        """Labels and screens, optionally filtered by a case-insensitive name substring."""
        needle = query.casefold() if query else None
        labels = []
        for key, value in _renforge_explain_namemap().items():
            # Ren'Py keys the namemap by the node itself, which hashes as its name.
            name = key if isinstance(key, builtins.str) else getattr(value, "name", None)
            if not isinstance(name, builtins.str) or name.startswith("_"):
                continue
            if value.__class__.__name__ != "Label":
                continue
            if needle and needle not in name.casefold():
                continue
            where = _renforge_explain_loc(value) or {}
            labels.append({"name": name, "file": where.get("file"), "line": where.get("line")})
        labels.sort(key=_renforge_explain_sort_key)
        label_total = len(labels)

        layers = list(getattr(renpy.config, "layers", None) or ()) + list(getattr(renpy.config, "top_layers", None) or ())
        screens = []
        for name, variant, screen in _renforge_explain_screens():
            if name.startswith("_") or (needle and needle not in name.casefold()):
                continue
            where = _renforge_explain_loc(screen) or {}
            params = getattr(screen, "parameters", None)
            shown_on = []
            for layer in layers:
                try:
                    if renpy.get_screen(name, layer=layer) is not None:
                        shown_on.append(layer)
                except Exception:
                    continue
            screens.append({
                "name": name,
                "variant": variant,
                "file": where.get("file"),
                "line": where.get("line"),
                "parameters": _renforge_explain_index_parameters(params),
                "shown_on": shown_on,
            })
        screens.sort(key=_renforge_explain_sort_key)

        files = {}
        for item in labels + screens:
            if item.get("file") is not None:
                files[item["file"]] = True
        base = getattr(renpy.config, "basedir", "") or ""
        on_disk = sum(1 for name in files if os.path.exists(os.path.join(base, name)))
        screen_total = len(screens)
        return {
            "ok": True,
            "query": query,
            "labels": labels[:limit],
            "label_total": label_total,
            "screens": screens[:limit],
            "screen_total": screen_total,
            "truncated": label_total > limit or screen_total > limit,
            "files": {"total": len(files), "on_disk": on_disk},
        }


    def _renforge_explain_label(name, limit):
        """A label's statements, flattened depth first; an empty label follows Ren'Py's fall-through.

        The fall-through stops after 50 labels or 2000 statements; when it
        stops with statements still after it, ``truncated`` is true."""
        node = _renforge_explain_namemap().get(name)
        if node is None or node.__class__.__name__ != "Label":
            return {"ok": False, "error": "unknown label"}
        where = _renforge_explain_loc(node) or {}
        state = {"entries": [], "limit": limit, "truncated": False, "file": where.get("file")}
        block = getattr(node, "block", None)
        fell_into = []
        hops = 0
        # True when a cap below stops the walk with statements still after it.
        cut = False
        while not block:
            # Ren'Py runs on past a label with no block: into the statements
            # after it, or into the next label's own block.
            follow = getattr(node, "next", None)
            if follow is None:
                break
            if hops >= 50:
                cut = True
                break
            hops += 1
            if follow.__class__.__name__ == "Label":
                node = follow
                fell_into.append(getattr(follow, "name", None))
                block = getattr(follow, "block", None)
                continue
            block = []
            while follow is not None and follow.__class__.__name__ != "Label":
                if len(block) >= 2000:
                    cut = True
                    break
                block.append(follow)
                follow = getattr(follow, "next", None)
        _renforge_explain_label_walk(block, 0, state)
        return {
            "ok": True,
            "label": name,
            "file": where.get("file"),
            "line": where.get("line"),
            "statements": state["entries"],
            "truncated": state["truncated"] or cut,
            **({"falls_into": fell_into} if fell_into else {}),
            **_renforge_explain_noted(state),
        }


    def _renforge_explain_sl_text(node):
        """A screen-language statement's positional arguments and its ``_RENFORGE_EXPLAIN_KEYWORDS`` properties."""
        parts = [_renforge_explain_str(item) for item in getattr(node, "positional", None) or ()]
        text = " ".join(parts)
        for pair in getattr(node, "keyword", None) or ():
            key = _renforge_explain_str(pair[0])
            if key in _RENFORGE_EXPLAIN_KEYWORDS:
                text += " %s %s" % (key, _renforge_explain_str(pair[1]))
        return text.strip()


    def _renforge_explain_for_target(node):
        """``(target, children)`` of a screen ``for``.

        Ren'Py 8 parses a tuple target (``for key, item in stock``) into a
        synthetic ``_sl2_i`` and a leading ``key, item = _sl2_i`` statement.
        That statement's text is read back, never run, as the target, and
        it is left out of the children; a single name is the variable."""
        variable = _renforge_explain_str(getattr(node, "variable", None))
        children = builtins.list(getattr(node, "children", None) or ())
        if variable == "_sl2_i" and children and children[0].__class__.__name__ == "SLPython":
            source = _renforge_explain_pysrc(getattr(children[0], "code", None)) or ""
            target, sep, rest = source.rpartition("=")
            if sep and target.strip() and rest.strip() == variable:
                return " ".join(target.split()), children[1:]
        return variable, children


    def _renforge_explain_screen_walk(nodes, depth, state):
        """Walk screen-language nodes; a node that cannot be read is skipped."""
        for node in nodes or ():
            if state["truncated"]:
                return
            try:
                _renforge_explain_screen_node(node, depth, state)
            except Exception:
                continue


    def _renforge_explain_screen_node(node, depth, state):
        """Emit one screen-language node and walk its children, branches or used screen."""
        kind = node.__class__.__name__
        loc = _renforge_explain_loc(node)
        emit = _renforge_explain_emit
        children = getattr(node, "children", None)
        if kind == "SLDisplayable":
            name = getattr(node, "name", None)
            if not isinstance(name, builtins.str):
                name = getattr(name, "__name__", None) or _renforge_explain_str(name)
            emit(state, depth, name, loc, _renforge_explain_sl_text(node))
            _renforge_explain_screen_walk(children, depth + 1, state)
        elif kind in ("SLIf", "SLShowIf"):
            first = "showif" if kind == "SLShowIf" else "if"
            for index, entry in enumerate(getattr(node, "entries", None) or ()):
                branch, cond_text = _renforge_explain_branch(index, entry[0], first)
                _renforge_explain_note(state, condition=cond_text)
                # A branch can set its parent's properties, such as a button's action.
                keywords = _renforge_explain_sl_text(types.SimpleNamespace(
                    keyword=getattr(entry[1], "keyword", None)))
                emit(state, depth, branch, loc, (cond_text + " : " + keywords) if keywords else cond_text)
                _renforge_explain_screen_walk(getattr(entry[1], "children", None), depth + 1, state)
        elif kind == "SLFor":
            target, children = _renforge_explain_for_target(node)
            text = "%s in %s" % (target, _renforge_explain_str(getattr(node, "expression", None)))
            _renforge_explain_note(state, binds=target)
            emit(state, depth, "for", loc, text)
            _renforge_explain_screen_walk(children, depth + 1, state)
        elif kind == "SLUse":
            emit(state, depth, "use", loc, _renforge_explain_str(getattr(node, "target", None)))
            _renforge_explain_screen_walk(getattr(getattr(node, "block", None), "children", None), depth + 1, state)
        elif kind == "SLPython":
            emit(state, depth, "python", loc, _renforge_explain_code_text(getattr(node, "code", None)))
        elif kind == "SLDefault":
            text = "%s = %s" % (_renforge_explain_str(getattr(node, "variable", None)),
                                _renforge_explain_str(getattr(node, "expression", None)))
            emit(state, depth, "default", loc, text)
        elif kind == "SLBlock" or children is not None:
            _renforge_explain_screen_walk(children, depth, state)
        else:
            emit(state, depth, kind, loc, "")


    def _renforge_explain_parameter_names(params):
        """Names a screen's parameters bind.

        Ren'Py 8.3's Signature keys its parameters by name; 8.0-8.2's
        ParameterInfo keeps (name, default) pairs and the *args/**kwargs names."""
        names = builtins.set()
        pairs = getattr(params, "parameters", None)
        if isinstance(pairs, builtins.dict):
            names.update(key for key in pairs if isinstance(key, builtins.str))
        elif _renforge_control_is_sequence(pairs):
            for pair in pairs:
                if _renforge_control_is_sequence(pair) and len(pair) == 2 and isinstance(pair[0], builtins.str):
                    names.add(pair[0])
        for extra in ("extrapos", "extrakw"):
            value = getattr(params, extra, None)
            if isinstance(value, builtins.str):
                names.add(value)
        return names


    def _renforge_explain_assigned(code):
        """Names a screen's ``$``/``python`` block assigns, found by parsing
        its source text (never running it); none when it does not parse."""
        import ast as _ast
        source = _renforge_explain_pysrc(code)
        if not source:
            return builtins.set()
        try:
            tree = _ast.parse(source)
        except SyntaxError:
            return builtins.set()
        return builtins.set(node.id for node in _ast.walk(tree)
                            if isinstance(node, _ast.Name) and isinstance(node.ctx, _ast.Store))


    def _renforge_explain_screen_locals(screen):
        """Names a screen binds in its own scope: its parameters, its
        ``default`` statements and the names its ``$``/``python`` blocks
        assign. A condition reads these from the screen, not from the store,
        so ``values`` leaves them out."""
        names = _renforge_explain_parameter_names(getattr(screen, "parameters", None))
        stack = builtins.list(getattr(getattr(screen, "ast", None), "children", None) or ())
        while stack:
            node = stack.pop()
            try:
                if node.__class__.__name__ == "SLDefault":
                    variable = getattr(node, "variable", None)
                    if isinstance(variable, builtins.str):
                        names.add(variable)
                elif node.__class__.__name__ == "SLPython":
                    names |= _renforge_explain_assigned(getattr(node, "code", None))
                for _label, children in _renforge_explain_branches(node):
                    stack.extend(children or ())
            except Exception:
                continue
        return names


    def _renforge_explain_screen_named(name, live=False):
        """``(name, variant, screen)`` for the screen called ``name``; None when there is none.

        The variant-less definition comes first. With ``live`` (a control
        shown now), the variant Ren'Py shows comes first instead: the first
        of ``config.variants`` that defines the screen, as
        ``renpy.display.screen.get_screen_variant`` picks it."""
        named = [(screen_name, variant, screen) for screen_name, variant, screen in _renforge_explain_screens()
                 if screen_name == name]
        if live:
            try:
                variants = builtins.list(getattr(renpy.config, "variants", None) or ())
            except Exception:
                variants = []
            for wanted in variants:
                for match in named:
                    if match[1] == wanted:
                        return match
        match = None
        for candidate in named:
            if match is None or (candidate[1] is None and match[1] is not None):
                match = candidate
        return match


    def _renforge_explain_screen(name, limit):
        """A screen's displayable tree, the variant-less definition first; none for a screen defined in Python."""
        match = _renforge_explain_screen_named(name)
        if match is None:
            return {"ok": False, "error": "unknown screen"}
        screen_name, variant, screen = match
        where = _renforge_explain_loc(screen) or {}
        head = {
            "ok": True,
            "screen": screen_name,
            "variant": variant,
            "file": where.get("file"),
            "line": where.get("line"),
            "parameters": _renforge_explain_parameters(getattr(screen, "parameters", None)) or None,
        }
        ast = getattr(screen, "ast", None)
        if ast is None:
            head.update({"nodes": [], "truncated": False, "reason": "screen defined in Python"})
            return head
        state = {"entries": [], "limit": limit, "truncated": False, "file": where.get("file"),
                 "bound": _renforge_explain_screen_locals(screen)}
        _renforge_explain_screen_walk(getattr(ast, "children", None), 0, state)
        head.update({"nodes": state["entries"], "truncated": state["truncated"]})
        head.update(_renforge_explain_noted(state))
        return head


    def _renforge_explain_branches(node):
        """``(label, children)`` pairs a screen-language node descends into."""
        kind = node.__class__.__name__
        if kind in ("SLIf", "SLShowIf"):
            first = "showif" if kind == "SLShowIf" else "if"
            branches = []
            for index, entry in enumerate(getattr(node, "entries", None) or ()):
                branch, cond_text = _renforge_explain_branch(index, entry[0], first)
                label = "%s %s" % (branch, cond_text) if cond_text else branch
                branches.append((label, getattr(entry[1], "children", None)))
            return branches
        if kind == "SLFor":
            target, children = _renforge_explain_for_target(node)
            label = "for %s in %s" % (target, _renforge_explain_str(getattr(node, "expression", None)))
            return [(label, children)]
        if kind == "SLUse":
            label = "use %s" % _renforge_explain_str(getattr(node, "target", None))
            return [(label, getattr(getattr(node, "block", None), "children", None))]
        children = getattr(node, "children", None)
        return [(None, children)] if children is not None else []


    def _renforge_explain_find(nodes, wanted, path):
        """Depth-first search of one screen's own tree for the SLDisplayable
        at ``wanted``; returns ``(node, conditions)`` or None."""
        for node in nodes or ():
            try:
                if (node.__class__.__name__ == "SLDisplayable"
                        and _renforge_location_tuple(getattr(node, "location", None)) == wanted):
                    return node, path
                for label, children in _renforge_explain_branches(node):
                    next_path = path + [label] if label else path
                    found = _renforge_explain_find(children, wanted, next_path)
                    if found is not None:
                        return found
            except Exception:
                continue
        return None


    # Paths to one statement that explain(id) reports; the rest are flagged.
    _RENFORGE_EXPLAIN_PATHS = 8
    # Screen searches one explain(id) makes; a cyclic ``use`` graph can have
    # factorially many paths, and past this the paths are flagged as cut.
    _RENFORGE_EXPLAIN_SEARCHES = 256


    def _renforge_explain_add_path(found, item, ctx):
        """Append ``item`` to ``found`` unless an identical path is there; flag
        ``ctx["more"]`` instead once it holds ``_RENFORGE_EXPLAIN_PATHS``."""
        for existing in found:
            if existing[0] is item[0] and existing[1] == item[1]:
                return
        if len(found) >= _RENFORGE_EXPLAIN_PATHS:
            ctx["more"] = True
        else:
            found.append(item)


    def _renforge_explain_paths(name, wanted, ctx):
        """Every path to the SLDisplayable at ``wanted`` in screen ``name``
        and the screens it uses.

        Returns ``(items, cuts)``: ``items`` are ``(node, conditions,
        screens, scopes)``, the ``screens`` entered on the way (this one
        first) as ``(name, variant, screen)``, and for each condition the
        index in ``screens`` of the screen whose scope it is read in;
        ``cuts`` names the screens, open further up, that this search did
        not re-enter.

        Ren'Py keeps a used screen's tree apart from the ``use`` statement's
        inline (transcluded) block, so a plain ``use name`` is followed into
        that screen; ``use expression`` names its screen only when it runs,
        so it is not. ``ctx`` lives for one request. ``open`` holds the
        screens being searched; a ``use`` back into one of them (a cycle) is
        not followed. ``memo`` holds a screen's paths when they did not
        depend on such a cut, so a screen shared by many paths is searched
        once, while a screen on a conditional cycle (which Ren'Py does
        render) is searched again from each entry, until
        ``_RENFORGE_EXPLAIN_SEARCHES`` searches."""
        if name in ctx["memo"]:
            return ctx["memo"][name], builtins.set()
        if name in ctx["open"]:
            return [], builtins.set([name])
        if ctx["searches"] >= _RENFORGE_EXPLAIN_SEARCHES:
            ctx["more"] = True
            return [], builtins.set()
        ctx["searches"] += 1
        # A live control: the screens it is in are the variants shown.
        match = _renforge_explain_screen_named(name, live=True)
        ast = getattr(match[2], "ast", None) if match is not None else None
        found = []
        cuts = builtins.set()
        if ast is not None:
            ctx["open"].add(name)
            try:
                _renforge_explain_collect(getattr(ast, "children", None), wanted, [], ctx, found, cuts)
            finally:
                ctx["open"].discard(name)
        cuts.discard(name)
        result = [(node, conditions, [match] + screens, scopes) for node, conditions, screens, scopes in found]
        if not cuts:
            ctx["memo"][name] = result
        return result, cuts


    def _renforge_explain_collect(nodes, wanted, path, ctx, found, cuts):
        """Add to ``found`` each path under ``nodes`` to the SLDisplayable at
        ``wanted``, following ``use`` as ``_renforge_explain_paths`` says, and
        to ``cuts`` the open screens a ``use`` was not followed into."""
        for node in nodes or ():
            try:
                if (node.__class__.__name__ == "SLDisplayable"
                        and _renforge_location_tuple(getattr(node, "location", None)) == wanted):
                    _renforge_explain_add_path(found, (node, path, [], [0] * len(path)), ctx)
                    continue
                for label, children in _renforge_explain_branches(node):
                    _renforge_explain_collect(children, wanted, path + [label] if label else path, ctx, found, cuts)
                target = getattr(node, "target", None)
                if node.__class__.__name__ == "SLUse" and type(target) is builtins.str:
                    inner_paths, inner_cuts = _renforge_explain_paths(target, wanted, ctx)
                    cuts |= inner_cuts
                    for inner, conditions, screens, scopes in inner_paths:
                        # The used screen's conditions are read in its own
                        # scope: one screen further along ``screens``.
                        _renforge_explain_add_path(found, (
                            inner, path + ["use " + target] + conditions, screens,
                            [0] * (len(path) + 1) + [scope + 1 for scope in scopes]), ctx)
            except Exception:
                continue


    def _renforge_explain_common(paths):
        """The leading conditions every path in ``paths`` shares."""
        shared = builtins.list(paths[0])
        for path in paths[1:]:
            size = 0
            while size < len(shared) and size < len(path) and shared[size] == path[size]:
                size += 1
            shared = shared[:size]
        return shared


    def _renforge_explain_statement_reply(node, screen_name, conditions, bound=(), scoped=None):
        """The reply for a statement found in ``screen_name``; ``bound`` are
        the names local to that screen, which ``values`` skips.

        ``scoped``, when given, pairs each condition ``values`` reads with
        the names local to the screen it is read in, so a name local to one
        screen is still read from the store for a condition of another, and
        with the scope whose loops it sees."""
        where = _renforge_explain_loc(node) or {}
        return {
            "defined_in_screen": screen_name,
            "statement": {
                "kind": _renforge_explain_name(getattr(node, "name", None)),
                "file": where.get("file"),
                "line": where.get("line"),
                "positional": [_renforge_explain_text(item) for item in getattr(node, "positional", None) or ()],
                "keywords": {
                    _renforge_explain_str(pair[0]): _renforge_explain_text(pair[1])
                    for pair in getattr(node, "keyword", None) or ()
                },
            },
            "conditions": list(conditions),
            "_bound": builtins.sorted(bound),
            **({"_scoped": scoped} if scoped is not None else {}),
        }


    def _renforge_explain_loop_scope(screens, scope):
        """The index in ``screens`` whose loops' names a condition read in
        ``screens[scope]`` sees: a used screen with no parameter list runs
        in a copy of its user's scope (Ren'Py's ``use``), one with a
        parameter list in its own."""
        while scope > 0 and getattr(screens[scope][2], "parameters", None) is None:
            scope -= 1
        return scope


    def _renforge_explain_statement(wanted, host=None):
        """The screen-language statement at ``(file, line)``, with its enclosing conditions.

        With ``host``, the screen a control is shown in, the search starts
        there and follows its ``use`` statements, so the conditions include
        the host's. When several paths lead to the statement (one screen used
        under ``if`` and ``else``), none is claimed: ``conditions`` are the
        leading conditions they all share and ``paths`` lists each. When paths
        were left out (``paths_truncated``, past ``_RENFORGE_EXPLAIN_PATHS``
        or ``_RENFORGE_EXPLAIN_SEARCHES``), an unseen path may share none, so
        ``conditions`` is empty. Without a host, or when that finds nothing,
        each screen's own tree is searched."""
        if isinstance(host, builtins.str):
            ctx = {"memo": {}, "open": builtins.set(), "more": False, "searches": 0}
            found, _cuts = _renforge_explain_paths(host, wanted, ctx)
            if found:
                node, _conditions, screens, _scopes = found[0]
                paths = [builtins.list(item[1]) for item in found]
                shared = [] if ctx["more"] else _renforge_explain_common(paths)
                locals_of = {}

                def scope_locals(screen):
                    if id(screen) not in locals_of:
                        locals_of[id(screen)] = builtins.sorted(_renforge_explain_screen_locals(screen))
                    return locals_of[id(screen)]

                # values reads every listed path's conditions when there are
                # several, or when paths were left out (none is then claimed),
                # else the shared ones, each in its own screen's scope.
                listed = len(paths) > 1 or ctx["more"]
                read = found if listed else [(None, found[0][1][:len(shared)], found[0][2], found[0][3])]
                scoped = [[[text, scope_locals(item[2][scope][2]), _renforge_explain_loop_scope(item[2], scope)]
                           for text, scope in zip(item[1], item[3])]
                          for item in read]
                reply = _renforge_explain_statement_reply(node, screens[-1][0], shared, scoped=scoped)
                if listed:
                    reply["paths"] = paths
                if ctx["more"]:
                    reply["paths_truncated"] = True
                return reply
        seen = set()
        for screen_name, _variant, screen in _renforge_explain_screens():
            ast = getattr(screen, "ast", None)
            if ast is None or id(ast) in seen:
                continue
            seen.add(id(ast))
            found = _renforge_explain_find(getattr(ast, "children", None), wanted, [])
            if found is not None:
                return _renforge_explain_statement_reply(
                    found[0], screen_name, found[1], bound=_renforge_explain_screen_locals(screen))
        return {"statement": None, "reason": "location not found in screen definitions"}


    # explain takes a control id from observe: that comes first, so a widget
    # published under the same string (``hub/door``) cannot take it.
    _RENFORGE_EXPLAIN_ID_ORDER = ("control_id", "id", "widget_id")

    def _renforge_h_explain_control(control_id):
        """A control's full record and the screen-language statement that built it, with its enclosing conditions."""
        focus, element, error = _renforge_resolve_ui_element({"id": control_id}, "explain",
                                                             keys=_RENFORGE_EXPLAIN_ID_ORDER)
        if error:
            return error
        widget = getattr(focus, "widget", None)
        # Every fact observe knows about the control; observe itself is compact.
        summary = {key: value for key, value in element.items() if not key.startswith("_")}
        if element.get("control_id"):
            summary["id"] = element["control_id"]
        if widget is not None:
            wanted = _renforge_source_tuple(widget)
        else:
            # A synthetic focus (a menu entry clipped out of view) has no
            # widget; discovery recorded its button's source on the record.
            wanted = _renforge_explain_parse_source(element.get("source"))
        if wanted is None:
            return {
                "ok": True,
                "control": summary,
                "statement": None,
                "reason": "built in Python; no screen-language location",
            }
        return dict(_renforge_explain_statement(wanted, element.get("screen")), ok=True, control=summary)


    def _renforge_explain_parse_source(source):
        """``(file, line)`` from a ``file:line`` string, or None when it is not one."""
        if not isinstance(source, builtins.str):
            return None
        filename, _sep, line = source.rpartition(":")
        try:
            wanted = _renforge_location_tuple((filename, builtins.int(line)))
        except ValueError:
            return None
        return wanted if filename else None


    def _renforge_h_explain_source(source, limit=200):
        """Explain a ``file:line`` reported as ``source`` by observe or input candidates.

        ``limit`` bounds the rows listed for a script statement's branches."""
        wanted = _renforge_explain_parse_source(source)
        if wanted is None:
            return {"ok": False, "error": "source must look like file:line"}
        found = _renforge_explain_statement(wanted)
        if found.get("statement") is None:
            script = _renforge_explain_script_statement(wanted, limit)
            if script is not None:
                return dict(script, ok=True, source=source)
        return dict(found, ok=True, source=source)


    # Characters of a script statement's text that ``source`` returns.
    _RENFORGE_EXPLAIN_STATEMENT_TEXT = 4000

    def _renforge_explain_script_statement(wanted, limit=200):
        """The script statements at ``(file, line)``, with their full text.

        A menu, ``if`` or ``while`` also lists what each branch does; those
        rows share ``limit``, and ``truncated`` says when it cut them."""
        script = getattr(getattr(renpy, "game", None), "script", None)
        found = []
        state = {"entries": [], "limit": limit, "truncated": False, "file": wanted[0]}
        for node in getattr(script, "all_stmts", None) or ():
            where = _renforge_explain_loc(node)
            if where is None or (where["file"], where["line"]) != wanted:
                continue
            texts = _renforge_explain_node_texts(node)
            text = "\n".join(text for _kind, text in texts)
            entry = {"kind": node.__class__.__name__, "text": text[:_RENFORGE_EXPLAIN_STATEMENT_TEXT]}
            if len(text) > _RENFORGE_EXPLAIN_STATEMENT_TEXT:
                # Apart from the branch rows' ``truncated``: the text itself is cut.
                entry["text_truncated"] = True
            if entry["kind"] in ("Menu", "If", "While"):
                # What each branch does, as explain(label) would list it.
                start = len(state["entries"])
                _renforge_explain_label_walk([node], 0, state)
                entry["statements"] = state["entries"][start:]
            found.append(entry)
            if len(found) >= 8:
                break
        if not found:
            return None
        return {"statement": None, "script": found, "truncated": state["truncated"],
                **_renforge_explain_noted(state)}


    def _renforge_explain_node_texts(node):
        """Searchable text a script statement carries: dialogue, Python, ``if`` and ``while`` conditions, captions."""
        kind = node.__class__.__name__
        texts = []
        what = getattr(node, "what", None)
        if isinstance(what, builtins.str):
            texts.append(("say", what))
        source = _renforge_explain_pysrc(getattr(node, "code", None))
        if source:
            texts.append(("python", source))
        if kind == "If":
            for entry in getattr(node, "entries", None) or ():
                if isinstance(entry[0], builtins.str):
                    texts.append(("if", entry[0]))
        elif kind == "While":
            condition = getattr(node, "condition", None)
            if isinstance(condition, builtins.str):
                texts.append(("while", condition))
        elif kind == "Menu":
            for item in getattr(node, "items", None) or ():
                caption = item[0] if isinstance(item[0], builtins.str) else ""
                condition = item[1] if isinstance(item[1], builtins.str) and item[1] else None
                texts.append(("choice", _renforge_explain_choice_text(caption, condition)))
        elif kind in ("Jump", "Call"):
            target = getattr(node, "target", None) if kind == "Jump" else getattr(node, "label", None)
            if isinstance(target, builtins.str):
                texts.append((kind.lower(), target))
        return texts


    # Statements that only run in story flow, never at init time.
    _RENFORGE_EXPLAIN_STORY_STATEMENTS = frozenset((
        "Say", "Menu", "Scene", "Show", "Hide", "With", "Jump", "Call", "Return",
        "Pass", "UserStatement", "If", "While",
    ))


    def _renforge_explain_parameters(params):
        """A screen's parameters as written: ``(items, title="")``.

        Ren'Py 8.3's Signature prints itself; 8.0-8.2's ParameterInfo keeps
        (name, default) pairs and the *args/**kwargs names.
        """
        if params is None:
            return None
        text = _renforge_explain_str(params)
        if text and not text.startswith("<"):
            return text
        pairs = getattr(params, "parameters", None)
        if not _renforge_control_is_sequence(pairs):
            return text
        parts = []
        for pair in pairs:
            if _renforge_control_is_sequence(pair) and len(pair) == 2:
                name, default = pair
                parts.append(builtins.str(name) if default is None else "%s=%s" % (name, default))
        if getattr(params, "extrapos", None):
            parts.append("*" + builtins.str(params.extrapos))
        if getattr(params, "extrakw", None):
            parts.append("**" + builtins.str(params.extrakw))
        return "(" + ", ".join(parts) + ")"


    def _renforge_explain_snippet(text, needle):
        """Up to 60 characters either side of the first case-insensitive ``needle``.

        The match is found as the search finds it, by ``casefold``, then
        mapped back to ``text``: folding changes length (sharp s folds to
        "ss"), so an index into the folded text is not one into ``text``.
        """
        folded_needle = needle.casefold()
        folded = []
        owners = []  # owners[i]: the index in ``text`` of folded character i
        for index, char in enumerate(text):
            piece = char.casefold()
            folded.append(piece)
            owners.extend([index] * len(piece))
        at = "".join(folded).find(folded_needle) if folded_needle else -1
        if at < 0:
            start, end = 0, len(needle)
        else:
            start = owners[at]
            last = at + len(folded_needle) - 1
            end = owners[last] + 1 if last < len(owners) else len(text)
        return text[max(0, start - 60):end + 60]


    def _renforge_explain_search(needle, limit):
        """Every loaded statement whose text contains ``needle``, with its enclosing label."""
        wanted = needle.casefold()
        script = getattr(getattr(renpy, "game", None), "script", None)
        matches = []
        truncated = False
        for node in getattr(script, "all_stmts", None) or ():
            try:
                found = [(kind, text) for kind, text in _renforge_explain_node_texts(node)
                         if wanted in text.casefold()]
            except Exception:
                continue
            if not found:
                continue
            if len(matches) >= limit:
                truncated = True
                break
            where = _renforge_explain_loc(node) or {}
            enclosing = _renforge_enclosing_label(
                where.get("file"), where.get("line") or 0,
                falls_through=node.__class__.__name__ in _RENFORGE_EXPLAIN_STORY_STATEMENTS)
            kind, text = found[0]
            matches.append({"kind": kind, "file": where.get("file"), "line": where.get("line"),
                            "label": enclosing, "text": _renforge_explain_text(_renforge_explain_snippet(text, needle))})
        # Screen language: displayable arguments, properties, and conditions.
        seen = set()
        for screen_name, _variant, screen in _renforge_explain_screens():
            ast = getattr(screen, "ast", None)
            if truncated or ast is None or id(ast) in seen:
                continue
            seen.add(id(ast))
            # Depth first in document order: children go on reversed, so the
            # first is popped first, and a cut keeps the earliest matches.
            stack = builtins.list(getattr(ast, "children", None) or ())[::-1]
            while stack and not truncated:
                node = stack.pop()
                try:
                    kind = node.__class__.__name__
                    texts = []
                    if kind == "SLDisplayable":
                        texts.append(_renforge_explain_sl_text(types.SimpleNamespace(
                            positional=getattr(node, "positional", None),
                            keyword=getattr(node, "keyword", None) or ())))
                        texts.extend(_renforge_explain_str(pair[1]) for pair in getattr(node, "keyword", None) or ())
                    elif kind in ("SLIf", "SLShowIf"):
                        for entry in getattr(node, "entries", None) or ():
                            texts.append(_renforge_explain_str(entry[0]))
                            texts.extend(_renforge_explain_str(pair[1]) for pair in getattr(entry[1], "keyword", None) or ())
                    elif kind == "SLPython":
                        texts.append(_renforge_explain_pysrc(getattr(node, "code", None)) or "")
                    elif kind == "SLFor":
                        # The loop header as written, its tuple target read back.
                        texts.append("%s in %s" % (_renforge_explain_for_target(node)[0],
                                                   _renforge_explain_str(getattr(node, "expression", None))))
                    hit = next((text for text in texts if wanted in text.casefold()), None)
                    below = []
                    for _label, children in _renforge_explain_branches(node):
                        below.extend(children or ())
                    stack.extend(below[::-1])
                except Exception:
                    continue
                if hit is None:
                    continue
                if len(matches) >= limit:
                    truncated = True
                    break
                where = _renforge_explain_loc(node) or {}
                matches.append({"kind": "screen", "file": where.get("file"), "line": where.get("line"),
                                "screen": screen_name,
                                "text": _renforge_explain_text(_renforge_explain_snippet(hit, needle))})
        return {"ok": True, "search": needle, "matches": matches, "truncated": truncated}


    # Bounds on one value read: entries per container and fields per object,
    # nesting depth, characters per string, values in all, paths named in cut.
    _RENFORGE_EXPLAIN_VALUE_FIELDS = 40
    _RENFORGE_EXPLAIN_VALUE_DEPTH = 3
    _RENFORGE_EXPLAIN_VALUE_TEXT = 200
    _RENFORGE_EXPLAIN_VALUE_NODES = 400
    _RENFORGE_EXPLAIN_VALUE_CUTS = 20
    # The engine's own slots for a type's MRO, namespace and name: reading
    # them runs no metaclass or game code.
    _RENFORGE_EXPLAIN_TYPE_MRO = builtins.type.__dict__["__mro__"]
    _RENFORGE_EXPLAIN_TYPE_DICT = builtins.type.__dict__["__dict__"]
    _RENFORGE_EXPLAIN_TYPE_NAME = builtins.type.__dict__["__name__"]
    # Exact scalar types whose value and text are the builtin's own.
    _RENFORGE_EXPLAIN_PLAIN_SCALARS = (builtins.str, builtins.int, builtins.float, builtins.bool, type(None))
    # An int wider than this is shown as a marker: its decimal text can pass
    # the interpreter's digit limit and fail the whole JSON reply.
    _RENFORGE_EXPLAIN_VALUE_INT_BITS = 1024

    def _renforge_explain_is_one_of(cls, kinds):
        """True when ``cls`` is one of ``kinds``, compared by identity: ``in``
        would call a game metaclass's ``__eq__`` or ``__hash__``."""
        for kind in kinds:
            if cls is kind:
                return True
        return False

    def _renforge_explain_type_name(value):
        """The name of ``value``'s type, read from the type's own slot."""
        try:
            name = _RENFORGE_EXPLAIN_TYPE_NAME.__get__(type(value))
        except Exception:
            return "object"
        if type(name) is not builtins.str or not name:
            return "object"
        return name[:80]

    def _renforge_explain_static(cls, name):
        """``(True, entry)`` for the first class in ``cls``'s MRO whose namespace
        holds ``name``, else ``(False, None)``. Nothing is looked up through
        ``getattr``, so no ``__getattr__``, property or descriptor runs."""
        for klass in _RENFORGE_EXPLAIN_TYPE_MRO.__get__(cls):
            namespace = _RENFORGE_EXPLAIN_TYPE_DICT.__get__(klass)
            # Exact string keys only: ``in`` would compare a game-defined key
            # that shares the hash of ``name``.
            for key, item in namespace.items():
                if type(key) is builtins.str and key == name:
                    return True, item
        return False, None

    def _renforge_explain_fields(value):
        """An object's instance ``__dict__``, read through the engine's own
        ``__dict__`` slot; None when the class has none or replaces it."""
        found, entry = _renforge_explain_static(type(value), "__dict__")
        # Only the interpreter's own slot kinds; a class that replaces
        # ``__dict__`` with a property or other descriptor is not read.
        if not found or not _renforge_explain_is_one_of(
                type(entry), (types.GetSetDescriptorType, types.MemberDescriptorType)):
            return None
        fields = entry.__get__(value, type(value))
        return fields if issubclass(type(fields), builtins.dict) else None

    def _renforge_explain_engine_containers():
        """Container types whose methods are engine code: the builtins and
        Ren'Py's revertable ones (a name an older Ren'Py lacks is skipped)."""
        kinds = [builtins.list, builtins.tuple, builtins.set, builtins.frozenset, builtins.dict]
        revertable = getattr(renpy, "revertable", None)
        for name in ("RevertableList", "RevertableDict", "RevertableDefaultDict", "RevertableSet"):
            kind = getattr(revertable, name, None)
            if isinstance(kind, builtins.type):
                kinds.append(kind)
        return builtins.tuple(kinds)

    def _renforge_explain_container(value):
        """``(size, iterator)`` over a list, tuple, set, frozenset or dict
        (items for a dict), read through the builtin base type's own methods
        so a subclass's overrides never run; None for anything else."""
        cls = type(value)
        for base in (builtins.dict, builtins.list, builtins.tuple, builtins.set, builtins.frozenset):
            if issubclass(cls, base):
                if base is builtins.dict:
                    return builtins.dict.__len__(value), builtins.iter(builtins.dict.items(value))
                return base.__len__(value), base.__iter__(value)
        return None

    def _renforge_explain_entry(mapping, name):
        """``(True, value)`` for the string key ``name`` of a dict, else ``(False, None)``.

        The entries are scanned through the builtin dict's own iteration and
        only exact string keys are compared, so a key object the game defines
        is never hashed or compared (its ``__eq__`` would run on a hash
        collision in a plain lookup)."""
        for key, item in builtins.dict.items(mapping):
            if type(key) is builtins.str and key == name:
                return True, item
        return False, None

    def _renforge_explain_key(key, state=None, path=""):
        """A dict key as text: a plain scalar as itself, anything else as ``<type>``.

        Key text is cut to ``_RENFORGE_EXPLAIN_VALUE_TEXT`` characters like a value,
        and a huge int key is its ``<int: N bits>`` marker; either cut is
        recorded in ``state`` at ``path``."""
        kind = type(key)
        if not _renforge_explain_is_one_of(kind, _RENFORGE_EXPLAIN_PLAIN_SCALARS):
            return "<%s>" % _renforge_explain_type_name(key)
        if kind is builtins.int and key.bit_length() > _RENFORGE_EXPLAIN_VALUE_INT_BITS:
            if state is not None:
                _renforge_explain_cut(state, path)
            return "<int: %d bits>" % key.bit_length()
        text = key if kind is builtins.str else builtins.repr(key)
        if len(text) > _RENFORGE_EXPLAIN_VALUE_TEXT:
            if state is not None:
                _renforge_explain_cut(state, path)
            text = text[:_RENFORGE_EXPLAIN_VALUE_TEXT - 3] + "..."
        return text

    def _renforge_explain_cut(state, path):
        """Record that the value at ``path`` was cut short."""
        state["truncated"] = True
        if len(state["cut"]) < _RENFORGE_EXPLAIN_VALUE_CUTS and path not in state["cut"]:
            state["cut"].append(path)

    def _renforge_explain_value(value, depth=0, state=None, path=""):
        """A store value as bounded data, read without running game code.

        Plain values come back as they are (strings cut to
        ``_RENFORGE_EXPLAIN_VALUE_TEXT`` characters). A container lists its first
        ``_RENFORGE_EXPLAIN_VALUE_FIELDS`` entries down to ``_RENFORGE_EXPLAIN_VALUE_DEPTH``
        levels, read through the builtin base type, so a game's own container
        class shows as ``{"type", "entries"}`` without its methods running.
        The top-level game object lists its simple public fields from its
        instance ``__dict__``; deeper objects show as ``<type>``. A cycle is
        ``<cycle>``. ``state`` counts values against ``_RENFORGE_EXPLAIN_VALUE_NODES``
        and records the paths it cut in ``cut``."""
        import enum as _enum
        if state is None:
            state = {"nodes": 0, "cut": [], "truncated": False, "open": builtins.set()}
        state["nodes"] += 1
        if state["nodes"] > _RENFORGE_EXPLAIN_VALUE_NODES:
            _renforge_explain_cut(state, path)
            return "<...>"
        cls = type(value)
        # An enum member first: an IntEnum or StrEnum is also an int or str.
        if issubclass(cls, _enum.Enum):
            return _renforge_explain_enum_value(value, state, path)
        if _renforge_explain_is_one_of(cls, _RENFORGE_EXPLAIN_PLAIN_SCALARS) or issubclass(
                cls, (builtins.str, builtins.int, builtins.float)):
            return _renforge_explain_scalar_value(value, state, path)
        container = _renforge_explain_container(value)
        if container is not None:
            return _renforge_explain_container_value(value, container, depth, state, path)
        if depth >= 1:
            return "<%s>" % _renforge_explain_type_name(value)
        return _renforge_explain_object_value(value, depth, state, path)

    def _renforge_explain_enum_value(value, state, path):
        """An enum member as ``Type.NAME``, its name read from the instance
        ``__dict__``, so no ``name`` property of the enum class runs; cut to
        ``_RENFORGE_EXPLAIN_VALUE_TEXT`` characters like a string."""
        fields = _renforge_explain_fields(value)
        if fields is None:
            fields = {}
        # Scanned for the exact string key: a lookup would compare a
        # game-defined key that shares the hash of "_name_".
        _found, member = _renforge_explain_entry(fields, "_name_")
        text = "%s.%s" % (_renforge_explain_type_name(value),
                          member if type(member) is builtins.str else "?")
        if len(text) > _RENFORGE_EXPLAIN_VALUE_TEXT:
            _renforge_explain_cut(state, path)
            text = text[:_RENFORGE_EXPLAIN_VALUE_TEXT - 3] + "..."
        return text

    def _renforge_explain_scalar_value(value, state, path):
        """A string, number, bool or None, read through the builtin type's own
        methods so a subclass's overrides never run: a string cut to
        ``_RENFORGE_EXPLAIN_VALUE_TEXT`` characters, an int wider than
        ``_RENFORGE_EXPLAIN_VALUE_INT_BITS`` as its ``<int: N bits>`` marker."""
        cls = type(value)
        if issubclass(cls, builtins.str):
            text = builtins.str.__str__(value)
            if len(text) > _RENFORGE_EXPLAIN_VALUE_TEXT:
                _renforge_explain_cut(state, path)
                text = text[:_RENFORGE_EXPLAIN_VALUE_TEXT - 3] + "..."
            return text
        if cls is builtins.bool or value is None:
            return value
        if issubclass(cls, builtins.int):
            number = builtins.int.__index__(value)
            if number.bit_length() > _RENFORGE_EXPLAIN_VALUE_INT_BITS:
                _renforge_explain_cut(state, path)
                return "<int: %d bits>" % number.bit_length()
            return number
        return builtins.float.__float__(value)

    def _renforge_explain_container_value(value, container, depth, state, path):
        """A list, tuple, set or dict's first entries, from the ``(size,
        iterator)`` that ``_renforge_explain_container`` returned for it; a
        game's own container class as ``{"type", "entries"}``."""
        import itertools as _itertools
        cls = type(value)
        size, iterator = container
        is_dict = issubclass(cls, builtins.dict)
        if id(value) in state["open"]:
            return "<cycle>"
        if depth >= _RENFORGE_EXPLAIN_VALUE_DEPTH:
            _renforge_explain_cut(state, path)
            return "<%s: %d entries>" % (_renforge_explain_type_name(value), size)
        if size > _RENFORGE_EXPLAIN_VALUE_FIELDS:
            _renforge_explain_cut(state, path)
        state["open"].add(id(value))
        try:
            if is_dict:
                view = {}
                for key, item in _itertools.islice(iterator, _RENFORGE_EXPLAIN_VALUE_FIELDS):
                    text = _renforge_explain_key(key, state, path)
                    name, count = text, 1
                    while name in view:
                        # Keys cut to the same text are told apart by a
                        # suffix that still fits the text cap.
                        count += 1
                        suffix = " (%d)" % count
                        base = text
                        if len(text) + len(suffix) > _RENFORGE_EXPLAIN_VALUE_TEXT:
                            base = text[:_RENFORGE_EXPLAIN_VALUE_TEXT - 3 - len(suffix)] + "..."
                        name = base + suffix
                    view[name] = _renforge_explain_value(item, depth + 1, state, "%s.%s" % (path, name))
            else:
                view = [_renforge_explain_value(item, depth + 1, state, "%s[%d]" % (path, index))
                        for index, item in builtins.enumerate(_itertools.islice(iterator, _RENFORGE_EXPLAIN_VALUE_FIELDS))]
        finally:
            state["open"].discard(id(value))
        if _renforge_explain_is_one_of(cls, _renforge_explain_engine_containers()):
            return view
        # A container class the game defines: its entries as the base type holds them.
        return {"type": _renforge_explain_type_name(value), "entries": view}

    def _renforge_explain_object_value(value, depth, state, path):
        """The top-level game object's simple public fields, read from its
        instance ``__dict__``; private names and callables are left out."""
        fields = _renforge_explain_fields(value)
        if fields is None:
            return {"type": _renforge_explain_type_name(value), "fields": None,
                    "unread": "no instance fields to read without running game code"}
        simple = {}
        state["open"].add(id(value))
        try:
            for key, item in builtins.dict.items(fields):
                if type(key) is not builtins.str or key.startswith("_") or callable(item):
                    continue
                if len(simple) >= _RENFORGE_EXPLAIN_VALUE_FIELDS:
                    _renforge_explain_cut(state, path)
                    break
                simple[key] = _renforge_explain_value(item, depth + 1, state, "%s.%s" % (path, key))
        finally:
            state["open"].discard(id(value))
        return {"type": _renforge_explain_type_name(value), "fields": simple}

    def _renforge_explain_path_parts(path):
        """A dotted variable path's names, each a Python identifier as the
        compiler stores it (NFKC-normalized); None when ``path`` is not one
        (a call, a subscript or an empty segment)."""
        import unicodedata as _unicodedata
        if type(path) is not builtins.str:
            return None
        parts = [_unicodedata.normalize("NFKC", part) for part in path.strip().split(".")]
        if not builtins.all(part.isidentifier() for part in parts):
            return None
        return parts

    def _renforge_explain_variable(path, attributes=False):
        """Read one store variable or dotted attribute path, never running game code.

        The walk stays in game data: it never steps into a module (renpy is in
        the store, and renpy.os.environ is the environment the game inherited)
        or reads a private (``_``) attribute after the first name, matching
        the public fields _renforge_explain_value lists. Dict keys are data
        and may start with ``_``. Attributes are looked up statically, in the
        instance ``__dict__`` and the class namespaces, so no ``__getattr__``,
        property, descriptor or method of a game class runs; a dict is read
        through the builtin dict's own methods; with ``attributes`` (a
        condition's operand, which Python reads as an attribute) a dict's
        keys are not steps. The value is bounded as
        ``_renforge_explain_value`` describes: ``size`` and ``truncated`` mark
        a long top-level container, and ``cut`` names deeper values cut short."""
        parts = _renforge_explain_path_parts(path)
        if parts is None:
            return {"error": "not a variable name"}
        # Scanned for the exact string key, as in a dict step below.
        found, value = _renforge_explain_entry(vars(renpy.store), parts[0])
        if not found:
            return {"error": "not defined"}
        for part in parts[1:]:
            cls = type(value)
            if issubclass(cls, types.ModuleType):
                return {"error": "not data (%s)" % _renforge_explain_type_name(value)}
            if not attributes and issubclass(cls, builtins.dict):
                found, entry = _renforge_explain_entry(value, part)
                if found:
                    value = entry
                    continue
            if part.startswith("_"):
                return {"error": "no field %s" % part}
            fields = _renforge_explain_fields(value)
            found, entry = _renforge_explain_entry(fields, part) if fields is not None else (False, None)
            if found:
                value = entry
                continue
            # A plain class attribute (a default the instance never set);
            # properties, methods and other descriptors are never read, since
            # that runs code.
            found, entry = _renforge_explain_static(cls, part)
            if not found or callable(entry) or _renforge_explain_static(type(entry), "__get__")[0]:
                return {"error": "no field %s" % part}
            value = entry
        if callable(value) or issubclass(type(value), types.ModuleType):
            return {"error": "not data (%s)" % _renforge_explain_type_name(value)}
        state = {"nodes": 0, "cut": [], "truncated": False, "open": builtins.set()}
        root = ".".join(parts)
        result = {"value": _renforge_explain_value(value, 0, state, root)}
        container = _renforge_explain_container(value)
        if container is not None and container[0] > _RENFORGE_EXPLAIN_VALUE_FIELDS:
            # Only the first entries are listed; read others by path (flags.some_key).
            result["size"] = container[0]
        if state["truncated"]:
            result["truncated"] = True
            # The variable itself being long is what size says.
            cut = [item for item in state["cut"] if item != root]
            if cut:
                result["cut"] = cut
        return result

    def _renforge_explain_read(path, attributes=False):
        """``_renforge_explain_variable``, with a failed read reported for that
        name alone: ``{"error": "not readable (<exception type>)"}``."""
        try:
            return _renforge_explain_variable(path, attributes)
        except Exception as exc:
            return {"error": "not readable (%s)" % _renforge_explain_type_name(exc)}

    def _renforge_explain_condition_names(text):
        """Variables a condition reads (names and dotted paths, not calls)."""
        import ast as _ast
        source = (text or "").strip()
        for prefix in ("if ", "elif ", "while ", "showif "):
            if source.startswith(prefix):
                source = source[len(prefix):]
        try:
            tree = _ast.parse(source, mode="eval")
        except SyntaxError:
            return []
        called = builtins.set(id(node.func) for node in _ast.walk(tree) if isinstance(node, _ast.Call))
        # The start of a dotted path (persistent in persistent.x) is not read
        # on its own; only the whole path is.
        inner = builtins.set(id(node.value) for node in _ast.walk(tree) if isinstance(node, _ast.Attribute))
        local = _renforge_explain_condition_locals(tree)
        names = []
        for node in _ast.walk(tree):
            if id(node) in called or id(node) in inner or not isinstance(node, (_ast.Name, _ast.Attribute)):
                continue
            parts, current = [], node
            while isinstance(current, _ast.Attribute):
                parts.append(current.attr)
                current = current.value
            if isinstance(current, _ast.Name) and id(current) not in local:
                names.append(".".join([current.id] + parts[::-1]))
        return names

    def _renforge_explain_condition_locals(tree):
        """ids of the Name nodes a comprehension or lambda inside ``tree`` binds.

        ``q`` in ``any(q.done for q in quests)`` is the comprehension's own,
        not a store variable. A comprehension's first iterable is read in
        the enclosing scope, so a name there stays a store variable."""
        import ast as _ast
        local = builtins.set()
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Lambda):
                args = node.args
                params = (builtins.list(getattr(args, "posonlyargs", None) or ()) + builtins.list(args.args)
                          + builtins.list(args.kwonlyargs) + [args.vararg, args.kwarg])
                bound = builtins.set(param.arg for param in params if param is not None)
                scope = [node.body]
            elif isinstance(node, (_ast.ListComp, _ast.SetComp, _ast.GeneratorExp, _ast.DictComp)):
                bound = builtins.set(name.id for generator in node.generators
                                     for name in _ast.walk(generator.target) if isinstance(name, _ast.Name))
                scope = [getattr(node, field) for field in ("elt", "key", "value") if hasattr(node, field)]
                for index, generator in enumerate(node.generators):
                    scope.append(generator.target)
                    scope.extend(generator.ifs)
                    if index:
                        scope.append(generator.iter)
            else:
                continue
            for part in scope:
                for name in _ast.walk(part):
                    if isinstance(name, _ast.Name) and name.id in bound:
                        local.add(id(name))
        return local

    def _renforge_explain_loop_targets(target):
        """Names a ``for`` target binds: ``i``, ``(key, value)``, ``a, (b, c)``."""
        import re as _re
        import unicodedata as _unicodedata
        words = _re.findall(r"\w+", _renforge_explain_str(target))
        return builtins.set(_unicodedata.normalize("NFKC", word) for word in words
                            if _unicodedata.normalize("NFKC", word).isidentifier())

    def _renforge_explain_note(state, condition=None, binds=None):
        """Record a walked condition, or a loop target, for explain's ``values``.

        Entry text is for reading: it is shortened and can carry the
        properties a branch sets after its condition, so ``values`` reads
        the raw condition recorded here instead."""
        if condition:
            state.setdefault("conditions", []).append(_renforge_explain_str(condition))
        if binds:
            state.setdefault("bound", builtins.set()).update(_renforge_explain_loop_targets(binds))

    def _renforge_explain_noted(state):
        """What a walk recorded with ``_renforge_explain_note``, under the
        private result keys ``_renforge_h_explain`` reads and then removes."""
        return {"_conditions": builtins.list(state.get("conditions") or ()),
                "_bound": builtins.sorted(state.get("bound") or ())}

    def _renforge_explain_condition_values(result, cut=None):
        """Current values of the variables behind the conditions in a result.

        ``conditions`` are the conditions enclosing an explained control
        (``"if x > 3"``, ``"for i in items"``), or ``_scoped`` holds them for
        each path with the names local to each screen; ``_conditions`` and ``_bound``
        are the raw conditions and loop targets a label, screen or script
        walk recorded. A name whose read fails is left out; the names whose
        value was cut short, or left out once the values pass
        ``_RENFORGE_EXPLAIN_REPLY_BYTES``, are appended to ``cut`` when it
        is given."""
        texts = []
        # Names a for loop binds are the loop's own, not store variables.
        bound = builtins.set(result.get("_bound") or ())
        scoped = result.get("_scoped")
        if scoped is not None:
            # Each condition with the names local to the screen it is read
            # in, and the scope whose loops it sees (_renforge_explain_loop_scope).
            paths = [[(text, builtins.frozenset(local), scope) for text, local, scope in path] for path in scoped]
        else:
            paths = [[(text, builtins.frozenset(), 0) for text in result.get("conditions") or ()]]
        for path in paths:
            # A loop's names belong to the conditions it encloses: the ones
            # after it on the path that see its scope.
            loops = {}
            for text, local, scope in path:
                if text.startswith("for "):
                    loops.setdefault(scope, builtins.set()).update(
                        _renforge_explain_loop_targets(text[4:].split(" in ", 1)[0]))
                elif scope in loops:
                    texts.append((text, local | loops[scope]))
                else:
                    texts.append((text, local))
        texts.extend((text, builtins.frozenset()) for text in result.get("_conditions") or ())
        values = {}
        budget = [_RENFORGE_EXPLAIN_REPLY_BYTES]
        for text, local in texts:
            for name in _renforge_explain_condition_names(text):
                root = name.split(".")[0]
                if name in values or root in bound or root in local:
                    continue
                if len(values) >= _RENFORGE_EXPLAIN_VALUE_FIELDS:
                    # Past the count of names one reply reads: named as cut,
                    # without reading it; read it alone.
                    if cut is not None and name not in cut:
                        cut.append(name)
                    continue
                # A condition reads ``state.ready`` as an attribute.
                read = _renforge_explain_read(name, attributes=True)
                if "value" not in read:
                    continue
                if not _renforge_explain_spend(budget, read["value"]):
                    # Past the reply's byte budget: named as cut, read it alone.
                    if cut is not None and name not in cut:
                        cut.append(name)
                    continue
                values[name] = read["value"]
                if read.get("truncated") and cut is not None:
                    cut.append(name)
        return values

    _RENFORGE_EXPLAIN_VARIABLES_MAX = 100
    # Bytes of encoded values one reply carries, across all names: each
    # value is bounded on its own, but many names (or many names for one
    # wide value) could still encode past the client's 64 MiB frame cap.
    _RENFORGE_EXPLAIN_REPLY_BYTES = 16 * 1024 * 1024

    def _renforge_explain_spend(budget, value):
        """Take ``value``'s encoded size from ``budget`` (a one-item list).

        The size is measured as the bridge sends replies: JSON with non-ASCII
        escaped, so a character outside the BMP costs 12 bytes. False, with
        nothing taken, when the value does not fit."""
        size = len(json.dumps(value))
        if size > budget[0]:
            budget[0] = -1
            return False
        budget[0] -= size
        return True

    def _renforge_h_explain(payload):
        """Explain game content from the loaded syntax trees, never evaluating its code.

        The one exception is ``id``: the control is found through the observe
        inventory, which calls each button action's ``get_selected()`` and
        ``get_sensitive()``, as Ren'Py does on every interaction.

        Payload: ``variables`` (a list of store names or dotted fields, read
        as data; pass it alone) or one selector handled by
        ``_renforge_h_explain_selected``. Label, screen, control and source
        results also carry ``values``, the current values of the plain
        variables their conditions read. All the values in one reply share
        ``_RENFORGE_EXPLAIN_REPLY_BYTES``. Errors: ``variables must be a list
        of names``, ``variables must not be empty``, ``pass variables alone,
        ...`` and the selector errors."""
        payload = payload or {}
        if payload.get("variables") is not None:
            names = payload["variables"]
            if isinstance(names, builtins.str) or not isinstance(names, (builtins.list, builtins.tuple)):
                return {"ok": False, "error": "variables must be a list of names"}
            if not names:
                return {"ok": False, "error": "variables must not be empty"}
            if any(payload.get(key) is not None for key in ("label", "screen", "id", "source", "search", "query")):
                return {"ok": False,
                        "error": "pass variables alone, without label, screen, id, source, search or query"}
            wanted = names[:_RENFORGE_EXPLAIN_VARIABLES_MAX]
            # One name whose read fails is an error entry; the others still return.
            reads = {}
            budget = [_RENFORGE_EXPLAIN_REPLY_BYTES]
            spent = False
            for name in wanted:
                if str(name) in reads:
                    # Asked for again: the reply holds it once, so it costs nothing more.
                    continue
                read = _renforge_explain_read(name)
                if not _renforge_explain_spend(budget, read):
                    # The reply's byte budget is spent: this name and the rest are left out.
                    spent = True
                    break
                reads[str(name)] = read
            return {"ok": True, "variables": reads, "truncated": spent or len(names) > len(wanted)}
        result = _renforge_h_explain_selected(payload)
        if result.get("ok") is not False:
            cut = []
            values = _renforge_explain_condition_values(result, cut)
            if values:
                # What the conditions above read right now.
                result["values"] = values
            if cut:
                # Values cut short; variables=[...] reads them alone, with their cut paths.
                result["values_truncated"] = cut
        # Walk notes feed values only; they are not part of the reply.
        result.pop("_conditions", None)
        result.pop("_bound", None)
        result.pop("_scoped", None)
        return result

    def _renforge_h_explain_selected(payload):
        """Answer explain for at most one selector.

        ``label`` (its statements), ``screen`` (its displayable tree), ``id``
        (a control's screen-language statement and enclosing conditions),
        ``source`` (``file:line``) or ``search`` (text in every loaded
        statement); none gives the label and screen index, filtered by
        ``query``. ``limit`` bounds entries (1-2000, default 200). Errors:
        ``pass at most one of ...``, ``<key> must be a string``, ``unknown
        label``/``unknown screen`` and ``search must not be empty``."""
        selectors = [key for key in ("label", "screen", "id", "source", "search") if payload.get(key) is not None]
        if len(selectors) > 1:
            return {"ok": False, "error": "pass at most one of label, screen, id, source, search"}
        for key in selectors:
            if not isinstance(payload.get(key), builtins.str):
                return {"ok": False, "error": "%s must be a string" % key}
        try:
            limit = builtins.int(payload.get("limit", 200))
        except (TypeError, ValueError):
            limit = 200
        limit = max(1, min(2000, limit))
        query = payload.get("query")
        if query is not None and not isinstance(query, builtins.str):
            return {"ok": False, "error": "query must be a string"}
        if not selectors:
            return _renforge_explain_index(query, limit)
        if selectors[0] == "label":
            return _renforge_explain_label(payload["label"], limit)
        if selectors[0] == "screen":
            return _renforge_explain_screen(payload["screen"], limit)
        if selectors[0] == "source":
            return _renforge_h_explain_source(payload["source"], limit)
        if selectors[0] == "search":
            if not payload["search"].strip():
                return {"ok": False, "error": "search must not be empty"}
            return _renforge_explain_search(payload["search"], limit)
        return _renforge_h_explain_control(payload["id"])


    # The bridge's block built the command table; explain adds its command.
    _RENFORGE_HANDLERS["explain"] = _renforge_h_explain
