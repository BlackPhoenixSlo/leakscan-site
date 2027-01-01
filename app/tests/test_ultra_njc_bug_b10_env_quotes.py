"""Regression tests (NJC BUG B10): _load_env_file strips matching quotes while parsing unquoted values identically."""
import importlib.util
import os
import pathlib
import sys

ULTRA = pathlib.Path(__file__).resolve().parent.parent.parent / "ultra"


def _load_L():
    saved = list(sys.path)
    sys.path.insert(0, str(ULTRA))
    try:
        spec = importlib.util.spec_from_file_location("njc_b10_ls", ULTRA / "live_stream_site.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved


def test_b10_load_env_strips_matching_quotes_and_preserves_unquoted(tmp_path, monkeypatch):
    """Fails on main: _load_env_file leaves literal surrounding quotes on quoted values."""
    L = _load_L()
    keys = (
        "NJC_TEST_PLAIN", "NJC_TEST_SPACES", "NJC_TEST_EQ", "NJC_TEST_EMPTY",
        "NJC_TEST_DQUOTE", "NJC_TEST_SQUOTE", "NJC_TEST_INNER", "NJC_TEST_PRESET",
        "NJC_TEST_MISMATCH",
    )
    for k in keys:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NJC_TEST_PRESET", "already_set")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment line\n"
        "\n"
        "NJC_TEST_PLAIN=plain_val\n"
        "  NJC_TEST_SPACES =  hello world  \n"
        "NJC_TEST_EQ=a=b=c\n"
        "NJC_TEST_EMPTY=\n"
        'NJC_TEST_DQUOTE="double_quoted"\n'
        "NJC_TEST_SQUOTE='single_quoted'\n"
        'NJC_TEST_INNER="it\'s ok"\n'
        'NJC_TEST_PRESET="should_not_override"\n'
        "NJC_TEST_MISMATCH=\"unclosed\n",
        encoding="utf-8",
    )
    L._load_env_file(str(env_file))

    # Unquoted values parse identically to main
    assert os.environ["NJC_TEST_PLAIN"] == "plain_val"
    assert os.environ["NJC_TEST_SPACES"] == "hello world"
    assert os.environ["NJC_TEST_EQ"] == "a=b=c"
    assert os.environ["NJC_TEST_EMPTY"] == ""
    assert os.environ["NJC_TEST_PRESET"] == "already_set"
    assert os.environ["NJC_TEST_MISMATCH"] == '"unclosed'

    # Matching outer quotes are stripped
    assert os.environ["NJC_TEST_DQUOTE"] == "double_quoted"
    assert os.environ["NJC_TEST_SQUOTE"] == "single_quoted"
    assert os.environ["NJC_TEST_INNER"] == "it's ok"
