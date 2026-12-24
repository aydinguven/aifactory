from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.references import references


class GenAiAccount(Base):
    """An AI Factory user's LiteLLM identity and the keys AI Factory issued for it.

    The personal API key is shown to the user once and never stored; only the
    LiteLLM token hash is kept so the key can be deleted on rotation. A
    separate workspace key is stored encrypted for AI assistants inside the
    user's workspaces. ``*_key_team`` records the LiteLLM team each key is
    bound to, so a tier change can be detected.
    """

    __tablename__ = "t_genai_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, info=references("t_users", "CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    litellm_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    personal_key_alias: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    personal_key_token: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    personal_key_team: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    # Injected into the user's new workspaces; encrypted, never shown.
    workspace_key_alias: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    workspace_key_token: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    workspace_key_team: Mapped[str] = mapped_column(
        String(255), default="", nullable=False
    )
    encrypted_workspace_key: Mapped[str] = mapped_column(
        Text, default="", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    rotated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
