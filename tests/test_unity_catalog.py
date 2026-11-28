"""Tests for the Unity Catalog setup script.

What can be tested offline is the part that is easy to get wrong and expensive to get
wrong: the grant set itself, and the `.env` rewrite that moves a live credential around.
Everything else in that module is an API call, and the real proof that the grants work is
`--verify`, which runs against the live warehouse and asserts that writes are refused by
the engine.

The grant-set test is not a tautology. It is the regression test for widening: `MODIFY`
or `ALL_PRIVILEGES` appearing in this list would silently undo the whole arrangement
while every other test in the suite still passed.
"""

import pytest

from scripts import unity_catalog as uc


@pytest.fixture(autouse=True)
def no_ambient_credentials(monkeypatch):
    """Clear the real tokens out of the process environment.

    `scripts.unity_catalog` falls back to `os.environ`, and importing anything in this
    project runs `load_dotenv()`, so the developer's own `.env` is loaded by the time a
    test runs. Without this fixture a test reading a temporary `.env` silently picks up
    the real admin token — and a failing assertion then prints a live credential into
    the test output. That happened once.
    """
    for name in ("DATABRICKS_TOKEN", "DATABRICKS_ADMIN_TOKEN", "DATABRICKS_HOST",
                 "DATABRICKS_HTTP_PATH"):
        monkeypatch.delenv(name, raising=False)


# ------------------------------------------------------------------- grants


def test_the_grant_set_is_three_privileges_and_no_more():
    """Hierarchical: USE on the way down, SELECT at the leaf. Nothing else."""
    granted = {(securable, tuple(privileges)) for securable, _, privileges in uc.GRANTS}

    assert granted == {
        ("catalog", ("USE_CATALOG",)),
        ("schema", ("USE_SCHEMA",)),
        ("table", ("SELECT",)),
    }


@pytest.mark.parametrize(
    "forbidden",
    ["MODIFY", "ALL_PRIVILEGES", "CREATE_TABLE", "MANAGE", "WRITE_FILES", "APPLY_TAG"],
)
def test_no_write_privilege_is_ever_granted(forbidden):
    everything = [p for _, _, privileges in uc.GRANTS for p in privileges]

    assert forbidden not in everything


def test_select_is_granted_on_the_table_not_the_schema():
    """A schema-level SELECT would also cover every table added later. The point of
    doing it per table is that a new table is unreadable until someone decides."""
    by_securable = {securable: privileges for securable, _, privileges in uc.GRANTS}

    assert "SELECT" in by_securable["table"]
    assert "SELECT" not in by_securable["schema"]
    assert "SELECT" not in by_securable["catalog"]


# ------------------------------------------------------------- warehouse id


def test_the_warehouse_id_is_read_out_of_the_http_path(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_HTTP_PATH=/sql/1.0/warehouses/abc123def456\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    assert uc.warehouse_id() == "abc123def456"


def test_an_http_path_with_no_warehouse_in_it_is_an_error(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_HTTP_PATH=/sql/protocolv1/o/0/cluster-id\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    with pytest.raises(SystemExit):
        uc.warehouse_id()


# --------------------------------------------------------------- env rewrite


def test_the_displaced_admin_token_is_kept_not_destroyed(monkeypatch, tmp_path):
    """The admin token is the only thing that can load data or grant anything. An
    overwrite that dropped it would cost a trip to the Databricks UI to make a new
    one — and worse, the loss would not be noticed until the next ingest."""
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_HOST=h\nDATABRICKS_TOKEN=dapi-admin\nOTHER=keep\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    uc.write_env("dapi-readonly")
    written = env.read_text()

    assert "DATABRICKS_ADMIN_TOKEN=dapi-admin" in written
    assert "DATABRICKS_TOKEN=dapi-readonly" in written
    assert "OTHER=keep" in written


def test_a_second_run_does_not_overwrite_the_preserved_admin_token(monkeypatch, tmp_path):
    """Rotation runs this twice. The second run must not record the read-only token
    it is replacing as the admin one, which would lose the admin token for good."""
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_ADMIN_TOKEN=dapi-admin\nDATABRICKS_TOKEN=dapi-old\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    uc.write_env("dapi-new")
    written = env.read_text()

    assert "DATABRICKS_ADMIN_TOKEN=dapi-admin" in written
    assert "dapi-old" not in written
    assert "DATABRICKS_TOKEN=dapi-new" in written


def test_the_token_is_added_when_the_file_has_no_token_line(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_HOST=h\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    uc.write_env("dapi-readonly")

    assert "DATABRICKS_TOKEN=dapi-readonly" in env.read_text()


def test_the_token_value_is_never_printed(monkeypatch, tmp_path, capsys):
    """It goes in a file, not in scrollback, shell history, or a transcript."""
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_TOKEN=dapi-admin\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    uc.write_env("dapi-secret-value")

    assert "dapi-secret-value" not in capsys.readouterr().out


# ----------------------------------------------------------------- the plane


def test_the_admin_plane_prefers_the_operator_credential(monkeypatch, tmp_path):
    """Once the swap has happened, DATABRICKS_TOKEN cannot read the permissions APIs
    at all — that is the feature. Admin calls have to use the admin credential."""
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_ADMIN_TOKEN=dapi-admin\nDATABRICKS_TOKEN=dapi-readonly\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    assert uc._admin_token() == "dapi-admin"


def test_before_the_swap_the_only_token_is_the_admin_one(monkeypatch, tmp_path):
    """First run: there is no DATABRICKS_ADMIN_TOKEN yet because nothing has been
    displaced, and DATABRICKS_TOKEN is still the admin PAT."""
    env = tmp_path / ".env"
    env.write_text("DATABRICKS_TOKEN=dapi-admin\n")
    monkeypatch.setattr(uc, "ENV_FILE", env)

    assert uc._admin_token() == "dapi-admin"


def test_the_app_token_is_the_one_under_test_not_the_admin_one(monkeypatch, tmp_path):
    """`--verify` must connect as the principal being tested. Falling back to the
    admin token here would make every denial check pass for the wrong reason — or
    rather fail, loudly, which is the better of the two ways to get this wrong."""
    env = tmp_path / ".env"
    env.write_text(
        "DATABRICKS_HOST=https://h/\nDATABRICKS_ADMIN_TOKEN=dapi-admin\n"
        "DATABRICKS_TOKEN=dapi-readonly\n"
    )
    monkeypatch.setattr(uc, "ENV_FILE", env)

    host, token = uc._env()

    assert (host, token) == ("h", "dapi-readonly")


# ------------------------------------------------------------------- expiry


def test_the_minted_token_expires():
    """The admin PAT it replaces has no expiry. A credential that cannot expire is
    one you will still be using when you have forgotten it exists."""
    assert 0 < uc.TOKEN_LIFETIME_SECONDS <= 365 * 24 * 3600
