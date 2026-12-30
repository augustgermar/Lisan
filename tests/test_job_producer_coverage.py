"""Static coverage for first-enqueue sites, not job execution or cadence."""

import ast
from pathlib import Path

from lisan.tools.jobs import JOB_TYPES

_PACKAGE = Path(__file__).resolve().parents[1] / "lisan"

# Keep these handlers available for existing or explicitly queued work without
# scheduling scans, LLM calls, or transcript replays on the hot path.
_NO_PRODUCER = {
    "ingest.scan_path": "The CLI scans the operator-selected path directly and queues downstream parsing.",
    "pattern.audit": "The audit runs directly from the CLI or Dreamer maintenance.",
    "skeptic.review_pattern": "Analyst calls the review directly with the selected pattern.",
    "writer.extract_turn": "Capture already processes the turn; automatic replay could write it twice.",
    "index.rebuild_record": "Capture indexes inline and schedules index.rebuild_all as a consistency net.",
    "manifest.regenerate": "No producer at this baseline; manifest scheduling is a separate change.",
}

# These two paths replay an existing queued type and cannot originate one.
_REQUEUES = {
    ("tools/escalation.py", "escalate_terminal_failure"),
    ("tools/jobs.py", "_requeue_recurring"),
}


def _call_name(call):
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _argument(call, name):
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _first_arg(call):
    return call.args[0] if call.args else _argument(call, "job_type")


def _bindings(tree):
    return {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _string(node, bindings):
    if isinstance(node, ast.Name):
        node = bindings.get(node.id)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _dynamic_types(path, function, value, trees):
    tree = trees[path]
    bindings = _bindings(tree)
    expr = ast.unparse(value) if value is not None else ""
    if (path, function, expr) == ("tools/capture.py", "enqueue_post_turn_jobs", "job_type"):
        # Follow the concrete post-turn planner, not job priorities or registry
        # strings. Count its specs only while capture calls the planner.
        assert any(
            isinstance(node, ast.Call) and _call_name(node) == "which_jobs_for_turn"
            for node in ast.walk(_function(tree, function))
        ), "post-turn enqueue no longer calls which_jobs_for_turn"
        policy = trees["tools/job_policy.py"]
        return {
            _string(_first_arg(node), _bindings(policy))
            for node in ast.walk(_function(policy, "which_jobs_for_turn"))
            if isinstance(node, ast.Call) and _call_name(node) == "_job_spec"
        }
    if (path, function, expr) == ("tools/scheduler.py", "schedule_task", "job_type"):
        kinds = bindings["_TASK_KINDS"]
        assert isinstance(kinds, ast.Dict)
        assert any(
            isinstance(node, ast.Call) and ast.unparse(node.func) == "_TASK_KINDS.get"
            for node in ast.walk(_function(tree, function))
        ), "scheduled enqueue no longer reads _TASK_KINDS"
        return {_string(v, bindings) for v in kinds.values}
    if path == "tools/delegation.py" and expr == "row['continuation_type']":
        return {
            _string(_argument(node, "continuation_type"), _bindings(other))
            for other in trees.values()
            for node in ast.walk(other)
            if isinstance(node, ast.Call)
            and _call_name(node) == "launch_group"
            and _argument(node, "continuation_type") is not None
        }
    raise AssertionError(f"Unclassified enqueue in {path}:{function}: {expr!r}")


def _function(tree, name):
    return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)


def _producer_types(trees):
    producers = set()
    for path, tree in trees.items():
        bindings = _bindings(tree)
        enqueuers = {"enqueue_job"} | {
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module in {"jobs", "lisan.tools.jobs"}
            for alias in node.names
            if alias.name == "enqueue_job" and alias.asname
        }
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or _call_name(call) not in enqueuers:
                continue
            value = _first_arg(call)
            kind = _string(value, bindings)
            if kind is not None:
                producers.add(kind)
                continue
            ancestor = call
            while ancestor in parents and not isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ancestor = parents[ancestor]
            function = getattr(ancestor, "name", "<module>")
            if (path, function) not in _REQUEUES:
                kinds = _dynamic_types(path, function, value, trees)
                assert kinds and None not in kinds, f"Unresolved producer in {path}:{call.lineno}"
                producers.update(kinds)
    return producers


def _assert_coverage(registered, producers, exceptions):
    assert not (unknown := (producers | exceptions.keys()) - registered), f"Unregistered types: {sorted(unknown)}"
    assert not (stale := producers & exceptions.keys()), f"Remove stale exceptions: {sorted(stale)}"
    assert all(reason.strip() for reason in exceptions.values()), "Each exception needs a reason"
    assert not (missing := registered - producers - exceptions.keys()), f"No producer or exception: {sorted(missing)}"


def test_every_job_type_has_a_producer_or_reason():
    trees = {
        p.relative_to(_PACKAGE).as_posix(): ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for p in sorted(_PACKAGE.rglob("*.py"))
    }
    _assert_coverage(JOB_TYPES, _producer_types(trees), _NO_PRODUCER)
