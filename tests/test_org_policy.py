"""One central policy for a firm of Windows PCs.

Three things have to hold for that to work: globs written once match Windows
paths however they are spelled, a folder can be marked confidential where it
lives, and every PC can fetch the same policy without ever being left with a
broken one. Windows paths are plain strings here, so this runs on any OS.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml
from typer.testing import CliRunner

from runner.cli_perimeter import policy_app
from runner.kernel.errors import PolicyError
from runner.kernel.types import SensitivityClass, ToolCall
from runner.policy import models
from runner.policy.classifier import PolicyClassifier, paths_in_text
from runner.policy.loader import load_policy, parse_policy

pytestmark = pytest.mark.unit


def document(**classes):
    return {
        "version": 1,
        "default": "deny",
        "classes": {"public": {"default": True}, **classes},
        "substrates": [
            {"id": "local", "kind": "ollama", "model": "qwen2.5:14b", "max_class": "restricted"}
        ],
        "rules": [{"match": {"class": "public"}, "allow": ["local"]}],
        "tools": {
            "allow": {"filesystem": ["C:/Users/*/Documents/**"]},
            "deny_paths": ["/**/.ssh/**"],
        },
    }


# ── Windows paths ─────────────────────────────────────────────────────────────


@pytest.fixture
def windows():
    return PolicyClassifier(
        parse_policy(
            document(
                restricted={
                    "paths": [
                        "/**/Clienti/**",
                        "C:/Users/*/Documents/Riservato/**",
                        "//fileserver/commesse/**",
                    ]
                }
            )
        )
    )


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Studio\Clienti\BG-114.pdf",
        r"D:/archivio/clienti/2024/x.docx",
        r"c:\users\mario\DOCUMENTS\riservato\offerta.pdf",
        r"C:\Users\Mario\Documents\Riservato",
        r"\\FileServer\Commesse\2024\x.xlsx",
        r"\\nas\dati\Clienti\a.pdf",
    ],
)
def test_windows_paths_match_the_central_globs(windows, path):
    assert windows.classify_path(path) is SensitivityClass.RESTRICTED


@pytest.mark.parametrize(
    "path", [r"C:\Users\Mario\Documents\Altro\x.pdf", r"\\fileserver\pubblico\x.pdf"]
)
def test_other_windows_paths_stay_at_the_default(windows, path):
    assert windows.classify_path(path) is SensitivityClass.PUBLIC


def test_a_posix_glob_does_not_cover_a_windows_drive():
    policy = parse_policy(document(restricted={"paths": ["/mnt/x/**"]}))
    assert policy.class_for_path(r"C:\mnt\x\y.pdf") is None


def test_windows_paths_are_found_in_free_text():
    text = (
        r"riassumi C:\Studio\Clienti\BG-114.pdf, poi \\fileserver\commesse\2024\x.docx "
        "e C:/Users/mario/Documents/Riservato/a.txt. Non https://example.it/C:/x"
    )
    found = paths_in_text(text)
    assert r"C:\Studio\Clienti\BG-114.pdf" in found
    assert r"\\fileserver\commesse\2024\x.docx" in found
    assert "C:/Users/mario/Documents/Riservato/a.txt" in found
    assert not any(p.lower().startswith("s:") for p in found)


def test_prose_with_colons_is_not_a_windows_path():
    assert paths_in_text("ore 10:30, rapporto 3:/2 e la nota a:b") == ()


def test_a_windows_path_in_a_prompt_or_a_tool_call_raises_the_class(windows):
    prompt = r"apri C:\Users\Mario\Documents\Riservato\offerta.pdf"
    assert windows.classify_text(prompt) is SensitivityClass.RESTRICTED
    call = ToolCall(id="1", name="filesystem", arguments={"path": r"\\fileserver\commesse\a.pdf"})
    assert windows.classify_call(call) is SensitivityClass.RESTRICTED


def test_deny_and_allow_lists_read_windows_paths():
    tools = parse_policy(document()).tools
    assert tools.permits_path("filesystem", r"C:\Users\Mario\Documents\a.txt")[0]
    assert not tools.permits_path("filesystem", r"C:\Users\Mario\Documents\.ssh\id")[0]
    assert not tools.permits_path("filesystem", r"C:\Windows\System32\config")[0]


# ── Marker files ──────────────────────────────────────────────────────────────


@pytest.fixture
def marked(tmp_path):
    models._marker_cache.clear()
    (tmp_path / "studio" / "Rossi" / "2024").mkdir(parents=True)
    (tmp_path / "studio" / "Rossi" / ".riservato").touch()
    (tmp_path / "studio" / "team").mkdir()
    (tmp_path / "studio" / "team" / ".interno").touch()
    (tmp_path / "studio" / "team" / "board").mkdir()
    (tmp_path / "studio" / "team" / "board" / ".riservato").touch()
    return parse_policy(
        document(restricted={"markers": [".riservato"]}, internal={"markers": [".interno"]})
    )


def test_a_marker_classifies_its_folder_and_everything_below(marked, tmp_path):
    rossi = tmp_path / "studio" / "Rossi"
    assert marked.class_for_path(str(rossi / "2024" / "offerta.pdf")) is SensitivityClass.RESTRICTED
    assert marked.class_for_path(str(rossi)) is SensitivityClass.RESTRICTED
    assert (
        marked.class_for_path(str(tmp_path / "studio" / "team" / "a.md"))
        is SensitivityClass.INTERNAL
    )
    assert marked.class_for_path(str(tmp_path / "studio" / "altro.md")) is None


def test_the_highest_marker_wins(marked, tmp_path):
    path = tmp_path / "studio" / "team" / "board" / "verbale.pdf"
    assert marked.class_for_path(str(path)) is SensitivityClass.RESTRICTED


def test_markers_are_cached_and_relative_paths_are_ignored(marked, tmp_path, monkeypatch):
    late = tmp_path / "studio" / "nuovo"
    late.mkdir()
    assert marked.class_for_path(str(late / "a.pdf")) is None
    (late / ".riservato").touch()
    assert marked.class_for_path(str(late / "a.pdf")) is None  # remembered for a minute
    models._marker_cache.clear()
    assert marked.class_for_path(str(late / "a.pdf")) is SensitivityClass.RESTRICTED

    monkeypatch.chdir(late)
    assert marked.class_for_path("a.pdf") is None


def test_an_unreadable_folder_is_not_an_error(marked, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert marked.class_for_path(str(locked / "x" / "a.pdf")) is None
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize("bad", ["", "..", "a/.riservato", r"a\.riservato"])
def test_a_marker_must_be_a_plain_file_name(bad):
    with pytest.raises(PolicyError, match="markers"):
        parse_policy(document(restricted={"markers": [bad]}))


def test_policy_show_prints_markers(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(document(restricted={"markers": [".riservato"]})))
    result = CliRunner().invoke(policy_app, ["show", "--path", str(path)])
    assert result.exit_code == 0, result.output
    assert ".riservato" in result.output


# ── policy pull ───────────────────────────────────────────────────────────────


@pytest.fixture
def server():
    """A policy server on loopback that wants the right key."""
    state = {"body": yaml.safe_dump(document()), "keys": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["keys"].append(self.headers.get("X-Annona-Key"))
            ok = self.headers.get("X-Annona-Key") == "segreto"
            self.send_response(200 if ok else 403)
            self.end_headers()
            self.wfile.write(state["body"].encode() if ok else b"no")

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{httpd.server_port}/policy.yaml"
    yield state
    httpd.shutdown()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ANNONA_HOME", str(tmp_path))
    monkeypatch.delenv("ANNONA_ORG_KEY", raising=False)
    (tmp_path / "policy.yaml").write_text("# old\n" + yaml.safe_dump(document()))
    return tmp_path


def pull(*args):
    return CliRunner().invoke(policy_app, ["pull", *args])


def test_pull_installs_a_valid_policy_and_keeps_the_previous_one(server, home):
    server["body"] = yaml.safe_dump(document(restricted={"markers": [".riservato"]}))
    (home / "org.key").write_text("segreto\n")
    result = pull(server["url"])
    assert result.exit_code == 0, result.output
    assert "changed" in result.output and "unchanged" not in result.output
    assert server["keys"] == ["segreto"]
    assert load_policy(home / "policy.yaml").classes[SensitivityClass.RESTRICTED].markers == (
        ".riservato",
    )
    assert (home / "policy.yaml.prev").read_text().startswith("# old")

    again = pull(server["url"], "--key", "segreto")
    assert again.exit_code == 0 and "unchanged" in again.output


def test_pull_keeps_the_current_policy_when_the_download_is_invalid(server, home):
    before = (home / "policy.yaml").read_text()
    server["body"] = yaml.safe_dump({**document(), "default": "allow"})
    result = pull(server["url"], "--key", "segreto")
    assert result.exit_code == 1
    assert "not valid" in result.output
    assert (home / "policy.yaml").read_text() == before
    assert not (home / "policy.yaml.prev").exists()
    assert [p.name for p in home.iterdir() if p.name.startswith(".policy-pull")] == []


def test_pull_keeps_the_current_policy_when_the_key_is_refused(server, home, monkeypatch):
    monkeypatch.setenv("ANNONA_ORG_KEY", "sbagliata")
    before = (home / "policy.yaml").read_text()
    result = pull(server["url"])
    assert result.exit_code == 1
    assert "could not download" in result.output
    assert (home / "policy.yaml").read_text() == before


def test_pull_refuses_plain_http_and_a_missing_key(home):
    assert pull("http://example.com/p.yaml", "--key", "k").exit_code == 1
    assert "no organisation key" in pull("https://example.com/p.yaml").output


def test_pull_applies_this_machines_local_model(server, home):
    (home / "machine.yaml").write_text("local_model: qwen2.5:7b\n")
    result = pull(server["url"], "--key", "segreto")
    assert result.exit_code == 0, result.output
    assert load_policy(home / "policy.yaml").substrate("local").model == "qwen2.5:7b"
