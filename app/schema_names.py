"""Database naming rules and the table list, without third-party imports.

The corporate database standard: table names start with ``t_``, index names
with ``x_``, and the database holds no foreign keys, functions or triggers.
The installer also reads this module, on hosts without SQLAlchemy.
"""

TABLE_PREFIX = "t_"
INDEX_PREFIX = "x_"

# First schema version that follows the standard. Releases up to 3.59.1 only
# know the unprefixed names.
STANDARD_SCHEMA_VERSION = 44
MIGRATIONS_TABLE = "t_aifactory_schema_migrations"

# The tables that existed before version 44, by their old names. New tables
# get a t_ name in their model and never belong here.
RENAMED_TABLES = (
    "aifactory_schema_migrations",
    "api_tokens",
    "assistant_settings",
    "bamboo_settings",
    "custom_templates",
    "deploy_registry_settings",
    "directory_settings",
    "directory_teams",
    "download_settings",
    "flavor_settings",
    "genai_accounts",
    "genai_settings",
    "jupyter_ai_settings",
    "k8s_applications",
    "k8s_projects",
    "kilo_code_settings",
    "logging_settings",
    "mlflow_deployment_events",
    "mlflow_deployments",
    "mlflow_image_release_events",
    "mlflow_image_releases",
    "mlflow_model_builds",
    "mlflow_server_settings",
    "mlflow_settings",
    "model_container_registry_settings",
    "nodes",
    "onboarding_progress",
    "onboarding_settings",
    "placement_tags",
    "session_settings",
    "skills",
    "template_settings",
    "user_group_quotas",
    "users",
    "worker_bootstrap_tickets",
    "workspace_images",
    "workspace_shares",
    "workspaces",
)


def bare_name(table: str) -> str:
    return table.removeprefix(TABLE_PREFIX)


def revert_script() -> str:
    """SQL giving the tables back the names that releases up to 3.59.1 use.

    Used when an update fails after its migration: the previous release would
    otherwise create empty tables next to the renamed ones and start without
    any data. The next upgrade renames them again.
    """
    statements = [
        f"ALTER TABLE {TABLE_PREFIX}{name} RENAME TO {name};" for name in RENAMED_TABLES
    ]
    statements.append(
        "DELETE FROM aifactory_schema_migrations "
        f"WHERE version >= {STANDARD_SCHEMA_VERSION};"
    )
    return "BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;\n"


# PostgreSQL types behind the enum columns; standard names were not asked for.
ENUM_TYPES = (
    "mlflowdeploymentstatus",
    "mlflowmodelbuildstatus",
    "nodestatus",
    "userrole",
    "workspacestatus",
)


def drop_script() -> str:
    """SQL removing the application tables under both generations of names.

    ``pg_restore --clean`` only drops what the archive contains, so an archive
    from the other generation would leave the current tables behind.
    """
    return "".join(
        f"DROP TABLE IF EXISTS {name} CASCADE;\n"
        for bare in RENAMED_TABLES
        for name in (f"{TABLE_PREFIX}{bare}", bare)
    ) + "".join(f"DROP TYPE IF EXISTS {name} CASCADE;\n" for name in ENUM_TYPES)
