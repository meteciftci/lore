import tomllib

from lore.agents.files import TOML_END, toml_block

FOREIGN = '\n[tui]\nflag = true\n\n[hooks.state."/x/hooks.json:session_start:0:0"]\ntrusted_hash = "a"\n'


def test_tables_added_inside_the_block_are_kept(tmp_path):
    part = toml_block(tmp_path / "config.toml", "mcp", "mcp_servers.lore", 'url = "http://x"')
    installed = part.add("")
    edited = installed.replace(TOML_END, FOREIGN + TOML_END)
    assert part.add(edited) == edited
    assert tomllib.loads(part.remove(edited)) == tomllib.loads(FOREIGN)


def test_wrong_block_is_repaired_without_losing_foreign_tables(tmp_path):
    part = toml_block(tmp_path / "config.toml", "mcp", "mcp_servers.lore", 'url = "http://x"')
    edited = part.add("").replace("http://x", "http://old").replace(TOML_END, FOREIGN + TOML_END)
    fixed = part.add(edited)
    data = tomllib.loads(fixed)
    assert data["mcp_servers"]["lore"] == {"url": "http://x"}
    assert data["tui"] == {"flag": True} and "hooks" in data
    assert part.add(fixed) == fixed
