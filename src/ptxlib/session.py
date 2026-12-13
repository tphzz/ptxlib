"""High-level typed ``PtxSession`` facade unifying ``PtxBuffer``, ``PtxPatchBuilder``, and ``PtxSessionEditor`` (L5)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import cast

from ._document import PtxBuffer as _BasePtxBuffer
from .aax_catalog import AaxPluginCatalog
from .diagnostics import (
    generate_missing_audio as _generate_missing_audio,
    get_relink_write_status as _get_relink_write_status,
    relink_check as _relink_check,
)
from .editor import PtxSessionEditor as _BasePtxSessionEditor
from .graph_export import (
    PtxRoutingGraph,
    build_routing_graph as _build_routing_graph,
    export_routing_graphml as _export_routing_graphml,
    export_routing_json as _export_routing_json,
    export_routing_mermaid as _export_routing_mermaid,
)
from .graph_html import (
    RoutingHtmlView,
    export_routing_html as _export_routing_html,
)
from .models import PtxGeneratedAudioReport, PtxRelinkReport, PtxRelinkWriteStatus, PtxUnsupportedTemplateError, TrackRef
from .parser import PtxSession as _BasePtxSession
from .patch_builder import PatchSummary, PtxPatchBuilder as _BasePtxPatchBuilder
from .tfx_presets import AaxPresetLibrary


class PtxSession(_BasePtxSession):
    """Decoded Pro Tools ``.ptx``/``.ptxt`` session with statically typed ``edit()`` and ``relink_check()``."""

    def edit(
        self,
        *,
        save_to: str | Path | None = None,
        catalog: AaxPluginCatalog | None = None,
        preset_library: AaxPresetLibrary | None = None,
    ) -> PtxSessionEditor:
        """Return a transactional :class:`PtxSessionEditor` for surgical edits on this session."""
        if self.info.is_legacy:
            raise PtxUnsupportedTemplateError(
                "Legacy Pro Tools v5-v9 sessions are read-only; editing requires a v10+ .ptx/.ptxt session"
            )
        return PtxSessionEditor(
            self, save_to=save_to, catalog=catalog, preset_library=preset_library,
        )

    def relink_check(
        self,
        search_dir: str | Path | None = None,
        *,
        search_dirs: Sequence[str | Path] = (),
        allow_external_paths: bool = False,
    ) -> PtxRelinkReport:
        """Audit referenced audio files on disk for presence, format match, and clip-bound validity."""
        return _relink_check(
            self,
            search_dir,
            search_dirs=search_dirs,
            allow_external_paths=allow_external_paths,
        )

    def relink_write_status(
        self,
        track: TrackRef,
        start_sample: int,
        *,
        clip_name: str | None = None,
    ) -> PtxRelinkWriteStatus:
        """Run read-only preflight verifying whether the clip placement can be safely relinked."""
        return _get_relink_write_status(self, track, start_sample, clip_name=clip_name)

    def generate_missing_audio(
        self,
        output_dir: str | Path | None = None,
        *,
        search_dirs: Sequence[str | Path] = (),
        mode: str = "silence",
        frequency_hz: float = 1000.0,
        gain_db: float = -18.0,
        dry_run: bool = False,
        overwrite: bool = False,
    ) -> PtxGeneratedAudioReport:
        """Synthesize placeholder WAV/AIFF audio files for missing session media."""
        return _generate_missing_audio(
            self,
            output_dir,
            search_dirs=search_dirs,
            mode=mode,
            frequency_hz=frequency_hz,
            gain_db=gain_db,
            dry_run=dry_run,
            overwrite=overwrite,
        )

    def routing_graph(
        self,
        *,
        include_sends: bool = True,
        include_sidechains: bool = True,
        include_vcas: bool = False,
        include_folders: bool = False,
        include_hardware_outputs: bool = True,
    ) -> PtxRoutingGraph:
        """Build a resolved routing graph of tracks, buses, sends, sidechains, and VCAs."""
        return _build_routing_graph(
            self,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
            include_hardware_outputs=include_hardware_outputs,
        )

    def to_mermaid(
        self,
        *,
        direction: str = "LR",
        group_by_stage: bool = True,
        include_sends: bool = True,
        include_sidechains: bool = True,
        include_vcas: bool = False,
        include_folders: bool = False,
        show_bus_labels: bool = False,
        focus_tracks: Sequence[str] | None = None,
    ) -> str:
        """Export this session's routing graph as a Mermaid ``flowchart`` diagram."""
        return _export_routing_mermaid(
            self,
            direction=direction,
            group_by_stage=group_by_stage,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
            show_bus_labels=show_bus_labels,
            focus_tracks=focus_tracks,
        )

    def to_graphml(
        self,
        *,
        include_sends: bool = True,
        include_sidechains: bool = True,
        include_vcas: bool = True,
        include_folders: bool = False,
    ) -> str:
        """Export this session's routing graph as standards-compliant GraphML XML."""
        return _export_routing_graphml(
            self,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
        )

    def to_routing_json(
        self,
        *,
        include_sends: bool = True,
        include_sidechains: bool = True,
        include_vcas: bool = True,
        include_folders: bool = False,
        indent: int = 2,
    ) -> str:
        """Export this session's routing graph as structured JSON."""
        return _export_routing_json(
            self,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
            indent=indent,
        )

    def to_routing_html(
        self,
        *,
        title: str | None = None,
        include_sends: bool = True,
        include_sidechains: bool = True,
        include_vcas: bool = True,
        include_folders: bool = True,
        include_hardware_outputs: bool = True,
        default_view: RoutingHtmlView = "main",
        focus_tracks: Sequence[str] | None = None,
    ) -> str:
        """Export this session's routing graph as a deterministic, self-contained interactive HTML document."""
        return _export_routing_html(
            self,
            title=title,
            include_sends=include_sends,
            include_sidechains=include_sidechains,
            include_vcas=include_vcas,
            include_folders=include_folders,
            include_hardware_outputs=include_hardware_outputs,
            default_view=default_view,
            focus_tracks=focus_tracks,
        )


class PtxBuffer(_BasePtxBuffer):
    """Mutable decrypted ``.ptx`` buffer whose ``.session`` is always the public :class:`PtxSession`."""

    _default_session_cls = PtxSession

    @property
    def session(self) -> PtxSession:
        """Return a lazily parsed public :class:`PtxSession` view of the current decrypted buffer."""
        return cast(PtxSession, super().session)


class PtxPatchBuilder(_BasePtxPatchBuilder):
    """Transactional batch patcher whose ``build_buffer()`` returns the unified :class:`PtxBuffer`."""

    _buffer_cls = PtxBuffer

    def build_buffer(self, *, validate: bool = True) -> tuple[PtxBuffer, PatchSummary]:
        """Execute queued steps on a single decrypted :class:`PtxBuffer` and return ``(buffer, summary)``."""
        buf, summary = super().build_buffer(validate=validate)
        return cast(PtxBuffer, buf), summary


class PtxSessionEditor(_BasePtxSessionEditor):
    """Transactional fluent editor whose ``.session`` and ``build_buffer().session`` are :class:`PtxSession`."""

    _session_cls = PtxSession
    _patch_builder_cls = PtxPatchBuilder

    @property
    def session(self) -> PtxSession:
        """Return the base parsed public :class:`PtxSession` opened by this editor."""
        return cast(PtxSession, super().session)

    def build_buffer(self) -> PtxBuffer:
        """Execute queued edits, validate structure, and return the decrypted :class:`PtxBuffer`."""
        return cast(PtxBuffer, super().build_buffer())
