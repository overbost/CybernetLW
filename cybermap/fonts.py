"""Make the bundled Chakra Petch / Share Tech Mono fonts available to cairo.

Cairo's toy text API resolves families through fontconfig. We generate a small
fontconfig file that includes the system configuration and adds the plugin's
bundled ``assets/fonts`` directory, then point ``FONTCONFIG_FILE`` at it before
cairo (or Pango) is imported. The cache lives in the plugin data dir.
"""

from __future__ import annotations

import os
from pathlib import Path
from xml.sax.saxutils import escape


def configure_fonts(plugin_dir: str | Path, data_dir: str | Path) -> Path | None:
    plugin_dir = Path(plugin_dir).resolve()
    fonts_dir = plugin_dir / "assets" / "fonts"
    if not fonts_dir.is_dir():
        return None
    data_path = Path(data_dir)
    try:
        data_path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    conf_path = data_path / "fonts.conf"
    cache_dir = data_path / ".fontconfig-cache"
    xml = (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n'
        "<fontconfig>\n"
        '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
        f"  <dir>{escape(str(fonts_dir))}</dir>\n"
        f"  <cachedir>{escape(str(cache_dir))}</cachedir>\n"
        "</fontconfig>\n"
    )
    try:
        if not conf_path.exists() or conf_path.read_text(encoding="utf-8") != xml:
            conf_path.write_text(xml, encoding="utf-8")
        os.environ["FONTCONFIG_FILE"] = str(conf_path)
        return conf_path
    except OSError:
        return None
