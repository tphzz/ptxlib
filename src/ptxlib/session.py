"""Public ``PtxSession`` facade extending ``ParsedPtxSession`` with transactional ``edit()`` (L5)."""

from __future__ import annotations

from pathlib import Path

from ._core.aax_catalog import AaxPluginCatalog
from ._core.models import PtxUnsupportedTemplateError
from ._core.tfx_presets import AaxPresetLibrary
from ._parsing.parser import ParsedPtxSession
from ._patching.document import set_default_session_cls
from .editor import PtxSessionEditor


class PtxSession(ParsedPtxSession):
    """Decoded Pro Tools ``.ptx``/``.ptxt`` session with statically typed :meth:`edit`."""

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


set_default_session_cls(PtxSession)
