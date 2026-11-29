"""Tests for Skill-dir separated config.toml + credentials.toml, zero priority chains, and --raw mode."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
import pytest
from tests.conftest import CliRunner

from searchmux.cli.app import cli
from searchmux.core.config import load_config, resolve_config_dir
from searchmux.core.models import SearchRequest
from tests.conftest import make_runtime


def test_skill_dir_separates_config_and_credentials_with_zero_env_or_priority(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    skill_dir = isolated_env / "my-search-skill"

    # 1. `searchmux -c <skill_dir> config init` creates config.toml (settings) + credentials.toml (keys)
    init_res = runner.invoke(cli, ["-c", str(skill_dir), "config", "init"])
    assert init_res.exit_code == 0
    cfg_path = skill_dir / "config.toml"
    cred_path = skill_dir / "credentials.toml"
    assert cfg_path.is_file()
    assert cred_path.is_file()
    assert not (skill_dir / "providers").exists()

    # Customize config.toml AND intentionally verify that putting [keys] in config.toml is IGNORED
    text = cfg_path.read_text(encoding="utf-8")
    text = text.replace("allow_paid = false", "allow_paid = true")
    text = text.replace('# state_db = "./state.db"', 'state_db = "./skill_state.db"')
    text = text.replace('# deepseek = "https://api.deepseek.com"', 'deepseek = "https://custom-ds.example.com"')
    text += '\n[keys]\nboobytrap = "must-ignore"\ndeepseek = "must-not-read-from-config-toml"\n'
    cfg_path.write_text(text, encoding="utf-8")

    # 2. `searchmux -c <skill_dir> config set-key deepseek` writes strictly into credentials.toml (NOT config.toml)
    set_res = runner.invoke(cli, ["-c", str(skill_dir), "config", "set-key", "deepseek", "--value", "sk-cred-secret-8888"])
    assert set_res.exit_code == 0
    assert "sk-cred-secret-8888" not in set_res.output
    assert "sk-cred-secret-8888" not in cfg_path.read_text(encoding="utf-8")
    assert "sk-cred-secret-8888" in cred_path.read_text(encoding="utf-8")

    # 3. Env vars MUST BE STRICTLY IGNORED
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env-must-be-ignored")
    monkeypatch.setenv("YUANBAO_API_KEY", "yb-env-must-be-ignored")
    monkeypatch.setenv("NS_DEFAULT_BUDGET", "999.0")

    loaded = load_config(skill_dir)
    assert loaded.allow_paid is True
    assert loaded.db_path == (skill_dir / "skill_state.db").resolve()
    assert loaded.keys == {"deepseek": "sk-cred-secret-8888"}  # ONLY credentials.toml!
    assert loaded.base_urls == {"deepseek": "https://custom-ds.example.com"}

    # Passing `-c <skill_dir>/config.toml` resolves identically to `-c <skill_dir>`
    assert load_config(cfg_path).keys == {"deepseek": "sk-cred-secret-8888"}

    # 4. Runtime uses credentials.toml key and scrubs it from upstream errors
    def leaking_handler(request: HttpRequest) -> HttpResponse:
        assert request.headers.get("authorization") == "Bearer sk-cred-secret-8888"
        return HttpResponse(500, text="upstream echoed sk-cred-secret-8888 in error")

    rt_leak = make_runtime(isolated_env, leaking_handler, config_file=skill_dir)
    leak_res = runner.invoke(cli, ["search", "boom", "-p", "deepseek"], obj=rt_leak)
    assert leak_res.exit_code == 3
    assert "sk-cred-secret-8888" not in leak_res.output

    # 5. `config show` masks key and never leaks plaintext
    show_res = runner.invoke(cli, ["-c", str(skill_dir), "config", "show"])
    assert show_res.exit_code == 0
    assert "sk-cred-secret-8888" not in show_res.output
    show_data = json.loads(show_res.output)
    assert show_data["paths"]["credentials_file"] == str(cred_path.resolve())
    assert show_data["settings"]["allow_paid"] is True
    ds_entry = next(k for k in show_data["keys"] if k["provider"] == "deepseek")
    assert ds_entry["has_key"] is True and ds_entry["masked"] == "sk-***8888"

    # 6. `unset-key` removes from credentials.toml without touching config.toml
    unset_res = runner.invoke(cli, ["-c", str(skill_dir), "config", "unset-key", "deepseek"])
    assert unset_res.exit_code == 0
    assert "deepseek" not in load_config(skill_dir).keys
    assert load_config(skill_dir).allow_paid is True


def test_deepseek_prefers_rich_summary_and_raw_mode_preserves_vendor_fields(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        return HttpResponse(
            200,
            json={
                "results": [
                    {
                        "title": "DeepSeek Guide",
                        "url": "https://api-docs.deepseek.com/guides/search",
                        "snippet": "short 100-char ui snippet",
                        "summary": "This is the full 700-char LLM-optimized summary with technical details.",
                        "authority": 0.96,
                        "site_icon": "data:image/png;base64,HUGE_NOISE_ICON",
                        "rerank_score": 2.5,
                    }
                ]
            },
        )

    rt = make_runtime(isolated_env, handler, keys={"deepseek": "sk-ds-key"}, config_overrides={"allow_paid": True})

    # Default normalized mode MUST choose rich `summary` over tiny `snippet`
    norm = rt.router.search(SearchRequest(query="test", use="deepseek"))
    assert norm.ok is True
    assert norm.results[0].snippet == "This is the full 700-char LLM-optimized summary with technical details."
    assert "results" in norm.to_dict() and "raw" not in norm.to_dict()

    # --raw mode returns cleaned vendor JSON (keeps `authority` & both snippet/summary, strips `site_icon`)
    raw_resp = rt.router.search(SearchRequest(query="test", use="deepseek", raw=True))
    assert raw_resp.ok is True
    payload = raw_resp.to_dict()
    assert "raw" in payload and "results" not in payload
    raw_item = payload["raw"]["results"][0]
    assert raw_item["authority"] == 0.96
    assert raw_item["snippet"] == "short 100-char ui snippet"
    assert raw_item["summary"].startswith("This is the full 700-char")
    assert "site_icon" not in raw_item


def test_context7_does_not_truncate_code_blocks_at_500_chars(isolated_env: Path) -> None:
    long_code_doc = "```tsx\n" + ("export default function Loading() { return <Skeleton />; }\n" * 20) + "```"
    assert len(long_code_doc) > 1000

    def handler(request: HttpRequest) -> HttpResponse:
        return HttpResponse(
            200,
            json={"results": [{"title": "Streaming", "url": "https://nextjs.org/docs", "content": long_code_doc}]},
        )

    rt = make_runtime(isolated_env, handler)
    resp = rt.router.search(SearchRequest(query="streaming", use="context7"))
    assert resp.ok is True
    assert resp.results[0].snippet == long_code_doc  # No 500-char chop!


def test_frozen_binary_auto_binds_executable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    fake_dir = tmp_path / "portable-skill"
    fake_dir.mkdir()
    fake_exe = fake_dir / "searchmux.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    assert resolve_config_dir() == fake_dir.resolve()
    assert resolve_config_dir(tmp_path / "override") == (tmp_path / "override").resolve()
