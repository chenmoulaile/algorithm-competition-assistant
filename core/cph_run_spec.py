"""Algorithm Competition Assistant - RunSpec: one run's complete description.

docs/REFACTOR_SPEC.md sec 5.1 target module. Captures source file, time and
memory limits, file-IO mode, output byte budget and comparison settings once
per run/batch, so serial, parallel, interactive and benchmark managers are
configured identically instead of each call site re-reading five settings.

Pure Python 3.8 stdlib at module level; ProcessManager is imported lazily in
create_manager() to keep module load light and cycle-free.
"""

from .cph_settings import get_settings, get_problem_io, get_problem_limits


def _int_or_zero(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


class RunSpec(object):
    """Immutable-style description of one run configuration."""

    __slots__ = ('source_file', 'syntax', 'run_settings', 'time_limit_ms',
                 'memory_limit_mb', 'io_spec', 'separate_stderr',
                 'output_limit', 'float_tolerance', 'regard_pe_as_ac')

    def __init__(self, source_file, syntax=None, run_settings=None,
                 time_limit_ms=None, memory_limit_mb=None, io_spec=None,
                 separate_stderr=True, output_limit=0, float_tolerance=0,
                 regard_pe_as_ac=False):
        self.source_file = source_file
        self.syntax = syntax
        self.run_settings = run_settings
        self.time_limit_ms = time_limit_ms
        self.memory_limit_mb = memory_limit_mb
        self.io_spec = dict(io_spec or {'mode': 'stdin', 'input': '', 'output': ''})
        self.separate_stderr = bool(separate_stderr)
        self.output_limit = _int_or_zero(output_limit)
        self.float_tolerance = float_tolerance or 0
        self.regard_pe_as_ac = bool(regard_pe_as_ac)

    @classmethod
    def from_settings(cls, source_file, syntax=None, time_limit_ms=None,
                      memory_limit_mb=None, settings=None):
        """Build a RunSpec from current settings and the problem's sidecars.

        Explicit ``time_limit_ms`` / ``memory_limit_mb`` arguments win (they
        come from the run panel's session/CLI overrides); otherwise fall back
        to the problem's Companion limits sidecar. Values left None are filled
        by ProcessManager from run_settings.
        """
        settings = settings if settings is not None else get_settings()
        limits = {}
        if source_file:
            try:
                limits = get_problem_limits(source_file) or {}
            except Exception:
                limits = {}
        tl = time_limit_ms if time_limit_ms is not None else limits.get('time_limit_ms')
        ml = memory_limit_mb if memory_limit_mb is not None else limits.get('memory_limit_mb')
        io_spec = get_problem_io(source_file) if source_file else None
        return cls(
            source_file=source_file,
            syntax=syntax,
            run_settings=settings.get('run_settings'),
            time_limit_ms=tl,
            memory_limit_mb=ml,
            io_spec=io_spec,
            separate_stderr=bool(settings.get('ignore_stderr', True)),
            output_limit=settings.get('max_output_bytes', 0),
            float_tolerance=settings.get('float_tolerance', 0),
            regard_pe_as_ac=bool(settings.get('regard_pe_as_ac', False)),
        )

    def apply_to_manager(self, manager, cap_in_manager=True):
        """Apply this spec's fields to a (duck-typed) process manager."""
        if self.io_spec and hasattr(manager, 'set_io_spec'):
            try:
                manager.set_io_spec(dict(self.io_spec))
            except Exception:
                pass
        if self.separate_stderr and hasattr(manager, 'set_separate_stderr'):
            manager.set_separate_stderr(True)
        if cap_in_manager and self.output_limit > 0 and hasattr(manager, 'set_output_limit'):
            manager.set_output_limit(self.output_limit)
        if self.time_limit_ms is not None and hasattr(manager, 'set_time_limit'):
            manager.set_time_limit(self.time_limit_ms)
        if self.memory_limit_mb is not None and hasattr(manager, 'set_memory_limit'):
            manager.set_memory_limit(self.memory_limit_mb)
        return manager

    def create_manager(self, cap_in_manager=True):
        """Create and configure a fresh ProcessManager for one test case.

        ``cap_in_manager=False`` is used by the serial panel, which shows a
        visible truncation marker via Tester.__on_out's clamp_output(); the
        verdict still receives output_capped=True from that path.
        """
        from ..Modules.ProcessManager import ProcessManager
        manager = ProcessManager(self.source_file, self.syntax,
                                 run_settings=self.run_settings)
        return self.apply_to_manager(manager, cap_in_manager=cap_in_manager)
