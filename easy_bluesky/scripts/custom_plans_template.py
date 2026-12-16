"""custom_plans_template.py — starting point for a new plans file.

Copy to ``custom_plans.py`` (or any ``*.py`` in the profile's plans folder).
Scan numbers are handled by ``easy_bluesky_common`` (uploaded automatically with
re_startup_mongo.py); do not compute them in the plan.

* Take ``md=None`` as the last parameter and pass ``md=md`` to the scan -- the RE
  preprocessor then replaces a stale re-queued number at ``open_run``.
* Decorate the plan with ``@eb_plan`` only if it needs the final number *before*
  ``open_run`` (e.g. to build a file name): ``md["scan_num"]`` is then already resolved.
* PROGRESS BAR: the Experiments tab needs the number of EVENTS (one per
  ``trigger_and_read``) the plan will produce.  Bluesky's own scans report ``num_points``
  (scan points); if the plan takes several frames per point, or opens its run by hand
  (``open_run`` / ``run_wrapper``), state the total yourself:
      @expects_events(lambda a: a.num * a.num_frame)     # formula over the plan arguments
      md = declare_events(md, len(energies))              # total only known in the body
  The RE console warns when a run has no total or when the declared and actual counts differ.
"""


import bluesky.plans as bp

try:
    from easy_bluesky_common import eb_plan, expects_events, declare_events
except Exception:          # module not on the RE machine: plain plans, no progress-bar total
    def eb_plan(fn=None, *, events=None):
        return fn if fn is not None else (lambda f: f)

    def expects_events(events):
        return lambda f: f

    def declare_events(md, n):
        return dict(md or {})


@eb_plan
def example_scan(detectors, motor, start: float, stop: float, num: int, md=None):
    """Example plan using the standard metadata conventions."""
    md = md or {}
    file_suffix = f"_S_{md.get('scan_num', 0):04d}"   # final number, safe to use here
    yield from bp.scan(detectors, motor, start, stop, num, md=md)


@expects_events(lambda a: a.num * a.num_frame)      # frames per point -> more events than points
def example_scan_with_frames(detectors, motor, start: float, stop: float, num: int,
                             num_frame: int = 1, md=None):
    """Example: several frames at each point, so the total is num * num_frame events."""
    md = md or {}
    import bluesky.plan_stubs as bps

    def per_step(detectors, step, pos_cache):
        yield from bps.move_per_step(step, pos_cache)
        for _ in range(num_frame):
            yield from bps.trigger_and_read(list(detectors) + list(step.keys()))

    yield from bp.scan(detectors, motor, start, stop, num, per_step=per_step, md=md)
