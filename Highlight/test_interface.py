import sublime

from ..core.cph_resources import read_resource
from ..core.cph_settings import get_settings

#: Blocks of the new stylesheet are separated by this marker and emitted as
#: one <style> element each (see _blocks).
_BLOCK_SEP = '/*@block*/'


def panel_theme():
    """The theme the panel renders with: 'modern', 'rail' or 'classic'.

    'classic' is the original look, kept untouched under Highlight/classic/.
    Unknown setting values fall back to 'modern' rather than half-matching.
    """
    try:
        theme = str(get_settings().get('panel_theme', 'modern') or 'modern').lower()
    except Exception:
        return 'modern'
    return theme if theme in ('modern', 'rail', 'classic') else 'modern'


def is_classic():
    return panel_theme() == 'classic'


def _blocks(css):
    """The stylesheet as several <style> elements, one per block.

    minihtml discards an ENTIRE stylesheet when it meets a construct it
    cannot parse, and it does so silently: the panel just falls back to
    default link styling (blue, underlined) with no error in the console.
    Splitting the sheet means one unparsable block costs its own rules and
    nothing else.
    """
    out = []
    for part in (css or '').split(_BLOCK_SEP):
        part = part.strip()
        if part:
            out.append('<style>' + part + '</style>')
    return ''.join(out)


def get_test_styles(view):
    """The complete <style> markup for the panel's current theme.

    Callers prepend the return value as-is: it already carries its own
    <style> tags (one per block).
    """
    if is_classic():
        return '<style>' + read_resource('Highlight/classic/test_styles.css') + '</style>'
    return _blocks(read_resource('Highlight/test_styles.css'))

