"""Discord bot client bridging dedicated channels and DMs to the OpenAI Codex CLI."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import discord
from discord import app_commands

from codex_gateway.config import (
    VALID_EFFORT_LEVELS,
    VALID_SANDBOX_MODES,
    GatewayConfig,
    StateStore,
    build_hermes_context_block,
    get_available_codex_models,
    hermes_extra_dirs,
)
from codex_gateway.formatting import (
    extract_channel_mentions,
    extract_media_attachments,
    format_channel_backfill_block,
    format_codex_usage_report,
    format_context_usage,
    format_referenced_channel_block,
    format_streaming_preview,
    get_latest_codex_rate_limits,
    split_message,
    strip_bot_mention,
)
from codex_gateway.runner import CodexRunner, CodexRunResult

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})


def _is_dm_channel(channel: discord.abc.Messageable) -> bool:
    return isinstance(channel, discord.DMChannel)


def _sanitize_filename(name: str) -> str:
    keep = [c if (c.isalnum() or c in "._-") else "_" for c in name]
    return "".join(keep) or "attachment"


class ModelSelect(discord.ui.Select["ModelSelectView"]):
    """Interactive Discord dropdown for choosing the active channel model."""

    def __init__(
        self,
        bot: "CodexBot",
        channel_id: int,
        current_model: str | None,
    ) -> None:
        options = [
            discord.SelectOption(
                label="Default (sesuai config/akun)",
                value="__default__",
                description="Reset model channel ke default",
                default=(current_model is None),
            )
        ]
        for model_id, display_label in get_available_codex_models()[:24]:
            options.append(
                discord.SelectOption(
                    label=display_label[:100],
                    value=model_id[:100],
                    description=model_id[:100],
                    default=(current_model == model_id),
                )
            )
        super().__init__(
            placeholder="Pilih model Codex...",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.bot = bot
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        selected = self.values[0]
        new_model = None if selected == "__default__" else selected
        self.bot.state_store.update(self.channel_id, model=new_model)
        label_map = {opt.value: opt.label for opt in self.options}
        chosen_label = label_map.get(selected, selected)
        for opt in self.options:
            opt.default = opt.value == selected
        await interaction.response.edit_message(
            content=f"✅ Model channel diset ke **{chosen_label}** (`{new_model or 'default'}`).",
            view=self.view,
        )


class ModelSelectView(discord.ui.View):
    """View wrapper enforcing user authorization for ModelSelect."""

    def __init__(self, bot: "CodexBot", channel_id: int, current_model: str | None) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.add_item(ModelSelect(bot, channel_id, current_model))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in self.bot.config.allowed_user_ids:
            await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
            return False
        return True


class CodexBot(discord.Client):
    """Discord gateway bot for OpenAI Codex CLI."""

    def __init__(self, config: GatewayConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        super().__init__(intents=intents)

        self.config = config
        self.state_store = StateStore(config.state_file)
        self.runner = CodexRunner(config.codex_bin)
        self._turns = self.runner.turns
        self.tree = app_commands.CommandTree(self)
        self._register_slash_commands()

    def _is_authorized_context(
        self, user_id: int, channel: discord.abc.Messageable | None
    ) -> bool:
        if channel is None or not hasattr(channel, "id"):
            return False
        channel_id = int(getattr(channel, "id"))
        parent_id_raw = getattr(channel, "parent_id", None)
        parent_id = int(parent_id_raw) if parent_id_raw is not None else None
        return self.config.is_authorized(
            user_id,
            channel_id,
            _is_dm_channel(channel),
            parent_channel_id=parent_id,
        )

    def _effective_workdir(self, channel_id: int) -> Path:
        st = self.state_store.get(channel_id)
        if st.workdir:
            p = Path(st.workdir).expanduser()
            if p.is_dir():
                return p
        return self.config.default_workdir

    def _effective_sandbox(self, channel_id: int) -> str:
        st = self.state_store.get(channel_id)
        return st.sandbox or self.config.default_sandbox

    def _effective_model(self, channel_id: int) -> str | None:
        st = self.state_store.get(channel_id)
        return st.model if st.model is not None else self.config.default_model

    def _effective_effort(self, channel_id: int) -> str | None:
        st = self.state_store.get(channel_id)
        return st.effort if st.effort is not None else self.config.default_effort

    async def _new_session(self, cid: int) -> None:
        if self.runner.is_running(cid):
            await self.runner.stop(cid)
        self.state_store.update(cid, thread_id=None, last_usage=None, last_context_tokens=None)

    def _resume_session(self, cid: int, thread_id: str) -> str:
        if self.runner.is_running(cid):
            return "⏳ Tunggu Codex selesai atau gunakan `/stop` sebelum `/resume`."
        self.state_store.update(cid, thread_id=thread_id, last_usage=None, last_context_tokens=None)
        return f"🔗 Channel di-bind ke thread `{thread_id}`."

    def _register_slash_commands(self) -> None:
        @self.tree.command(name="new", description="Mulai sesi Codex baru di channel ini")
        async def slash_new(interaction: discord.Interaction) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            cid = interaction.channel.id
            await self._new_session(cid)
            await interaction.response.send_message("🆕 Sesi Codex di-reset. Pesan berikutnya mulai thread baru.")

        @self.tree.command(name="stop", description="Hentikan proses Codex yang sedang berjalan")
        async def slash_stop(interaction: discord.Interaction) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            stopped = await self.runner.stop(interaction.channel.id)
            msg = "🛑 Proses Codex dihentikan." if stopped else "ℹ️ Tidak ada proses Codex yang aktif."
            await interaction.response.send_message(msg)

        @self.tree.command(name="status", description="Lihat status sesi Codex di channel ini")
        async def slash_status(interaction: discord.Interaction) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            await interaction.response.send_message(self._format_status(interaction.channel.id))

        @self.tree.command(name="model", description="Pilih atau set model Codex untuk channel ini")
        @app_commands.describe(name="Nama model (kosongkan untuk dropdown)")
        async def slash_model(interaction: discord.Interaction, name: str | None = None) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            cid = interaction.channel.id
            if name:
                cleaned = None if name.strip().lower() in ("default", "reset") else name.strip()
                self.state_store.update(cid, model=cleaned)
                await interaction.response.send_message(
                    f"✅ Model channel diset ke `{cleaned or 'default'}`."
                )
                return
            st = self.state_store.get(cid)
            view = ModelSelectView(self, cid, st.model)
            await interaction.response.send_message(
                f"Model aktif: `{self._effective_model(cid) or 'default'}`",
                view=view,
            )

        @self.tree.command(name="effort", description="Set reasoning effort Codex")
        @app_commands.describe(level="Level reasoning effort")
        @app_commands.choices(
            level=[
                app_commands.Choice(name="low", value="low"),
                app_commands.Choice(name="medium", value="medium"),
                app_commands.Choice(name="high", value="high"),
                app_commands.Choice(name="xhigh", value="xhigh"),
                app_commands.Choice(name="default (reset)", value="default"),
            ]
        )
        async def slash_effort(interaction: discord.Interaction, level: str) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            val = level.strip().lower()
            if val in ("default", "reset", "none"):
                self.state_store.update(interaction.channel.id, effort=None)
                await interaction.response.send_message("✅ Effort di-reset ke default.")
                return
            if val not in VALID_EFFORT_LEVELS:
                await interaction.response.send_message(
                    f"❌ Effort harus salah satu dari: {', '.join(VALID_EFFORT_LEVELS)} (atau `default`).",
                    ephemeral=True,
                )
                return
            self.state_store.update(interaction.channel.id, effort=val)
            await interaction.response.send_message(f"✅ Effort channel diset ke `{val}`.")

        @self.tree.command(name="sandbox", description="Set sandbox mode Codex")
        @app_commands.describe(mode="Mode sandbox")
        @app_commands.choices(
            mode=[
                app_commands.Choice(name="read-only", value="read-only"),
                app_commands.Choice(name="workspace-write", value="workspace-write"),
                app_commands.Choice(name="danger-full-access", value="danger-full-access"),
            ]
        )
        async def slash_sandbox(interaction: discord.Interaction, mode: str) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            val = mode.strip().lower()
            if val not in VALID_SANDBOX_MODES:
                await interaction.response.send_message(
                    f"❌ Sandbox harus salah satu dari: {', '.join(VALID_SANDBOX_MODES)}.",
                    ephemeral=True,
                )
                return
            self.state_store.update(interaction.channel.id, sandbox=val)
            await interaction.response.send_message(f"✅ Sandbox channel diset ke `{val}`.")

        @self.tree.command(name="workdir", description="Set working directory Codex untuk channel ini")
        @app_commands.describe(path="Absolute path direktori kerja")
        async def slash_workdir(interaction: discord.Interaction, path: str) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            target = Path(path).expanduser().resolve()
            if not target.is_dir():
                await interaction.response.send_message(
                    f"❌ Direktori tidak ditemukan: `{target}`", ephemeral=True
                )
                return
            self.state_store.update(interaction.channel.id, workdir=str(target))
            await interaction.response.send_message(f"✅ Workdir channel diset ke `{target}`.")

        @self.tree.command(name="resume", description="Bind channel ini ke Codex thread_id tertentu")
        @app_commands.describe(thread_id="Codex thread/session UUID")
        async def slash_resume(interaction: discord.Interaction, thread_id: str) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            assert interaction.channel is not None
            cleaned = thread_id.strip()
            await interaction.response.send_message(self._resume_session(interaction.channel.id, cleaned))

        @self.tree.command(name="usage", description="Cek sisa limit 5-jam & mingguan Codex")
        async def slash_usage(interaction: discord.Interaction) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            report = format_codex_usage_report(get_latest_codex_rate_limits())
            await interaction.response.send_message(report)

        @self.tree.command(name="quota", description="Alias /usage — cek sisa limit Codex")
        async def slash_quota(interaction: discord.Interaction) -> None:
            if not self._is_authorized_context(interaction.user.id, interaction.channel):
                await interaction.response.send_message("⛔ Unauthorized.", ephemeral=True)
                return
            report = format_codex_usage_report(get_latest_codex_rate_limits())
            await interaction.response.send_message(report)

        @self.tree.command(name="help", description="Daftar perintah Codex Discord Gateway")
        async def slash_help(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(self._format_help(), ephemeral=True)

    def _format_status(self, channel_id: int) -> str:
        st = self.state_store.get(channel_id)
        running = "🟢 Running" if self.runner.is_running(channel_id) else "⚪ Idle"
        ctx_str = format_context_usage(st.last_context_tokens, st.last_usage)
        return (
            f"**Codex Gateway Status**\n"
            f"- State: {running}\n"
            f"- Thread ID: `{st.thread_id or 'belum ada (akan dibuat otomatis)'}`\n"
            f"- Model: `{self._effective_model(channel_id) or 'default'}`\n"
            f"- Effort: `{self._effective_effort(channel_id) or 'default'}`\n"
            f"- Sandbox: `{self._effective_sandbox(channel_id)}`\n"
            f"- Workdir: `{self._effective_workdir(channel_id)}`\n"
            f"- Last usage: {ctx_str}"
        )

    def _format_help(self) -> str:
        return (
            "**Codex Discord Gateway Commands** (`/` atau `!`)\n"
            "- `/new` — Reset sesi & mulai thread Codex baru\n"
            "- `/stop` — Hentikan run Codex yang sedang berjalan\n"
            "- `/status` — Cek thread_id, model, effort, sandbox, workdir, token\n"
            "- `/usage` (`/quota`) — Cek sisa limit 5-jam & mingguan Codex\n"
            "- `/model [nama]` — Pilih model via dropdown atau set langsung\n"
            "- `/effort <low|medium|high|xhigh|default>` — Atur reasoning effort\n"
            "- `/sandbox <read-only|workspace-write|danger-full-access>` — Atur sandbox\n"
            "- `/workdir <path>` — Ganti direktori kerja channel\n"
            "- `/resume <thread_id>` — Sambung ke thread Codex tertentu\n"
            "- Lampirkan gambar/file langsung di Discord — otomatis diteruskan ke Codex (`-i` untuk gambar)\n"
            "- Mention `<#channel-lain>` — tarik pesan terakhir dari channel itu sebagai konteks"
        )

    async def setup_hook(self) -> None:
        try:
            if self.config.guild_id is not None:
                guild = discord.Object(id=self.config.guild_id)
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
            else:
                await self.tree.sync()
        except discord.DiscordException as exc:
            print(f"⚠️ Slash command sync gagal ({exc}); bot tetap lanjut connect.")

    async def on_ready(self) -> None:
        assert self.user is not None
        guild_names = ", ".join(f"{g.name}({g.id})" for g in self.guilds) or "(none)"
        print(f"🤖 Codex Gateway online sebagai {self.user} (id={self.user.id}) | guilds: {guild_names}")

    async def _handle_prefix_command(self, message: discord.Message, content: str) -> bool:
        if not content.startswith("!"):
            return False
        parts = content[1:].strip().split(maxsplit=1)
        if not parts:
            return False
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        cid = message.channel.id

        if cmd == "new":
            await self._new_session(cid)
            await message.reply("🆕 Sesi Codex di-reset. Pesan berikutnya mulai thread baru.")
            return True
        if cmd == "stop":
            stopped = await self.runner.stop(cid)
            await message.reply("🛑 Proses Codex dihentikan." if stopped else "ℹ️ Tidak ada proses Codex yang aktif.")
            return True
        if cmd == "status":
            await message.reply(self._format_status(cid))
            return True
        if cmd in ("usage", "quota"):
            await message.reply(format_codex_usage_report(get_latest_codex_rate_limits()))
            return True
        if cmd == "help":
            await message.reply(self._format_help())
            return True
        if cmd == "model":
            if not arg:
                st = self.state_store.get(cid)
                await message.reply(
                    f"Model aktif: `{self._effective_model(cid) or 'default'}`",
                    view=ModelSelectView(self, cid, st.model),
                )
            else:
                cleaned = None if arg.lower() in ("default", "reset") else arg
                self.state_store.update(cid, model=cleaned)
                await message.reply(f"✅ Model channel diset ke `{cleaned or 'default'}`.")
            return True
        if cmd == "effort":
            val = arg.lower()
            if val in ("default", "reset", "none"):
                self.state_store.update(cid, effort=None)
                await message.reply("✅ Effort di-reset ke default.")
            elif val in VALID_EFFORT_LEVELS:
                self.state_store.update(cid, effort=val)
                await message.reply(f"✅ Effort channel diset ke `{val}`.")
            else:
                await message.reply(f"❌ Effort valid: {', '.join(VALID_EFFORT_LEVELS)} / default")
            return True
        if cmd == "sandbox":
            val = arg.lower()
            if val in VALID_SANDBOX_MODES:
                self.state_store.update(cid, sandbox=val)
                await message.reply(f"✅ Sandbox channel diset ke `{val}`.")
            else:
                await message.reply(f"❌ Sandbox valid: {', '.join(VALID_SANDBOX_MODES)}")
            return True
        if cmd == "workdir":
            if not arg:
                await message.reply(f"Workdir aktif: `{self._effective_workdir(cid)}`")
            else:
                target = Path(arg).expanduser().resolve()
                if not target.is_dir():
                    await message.reply(f"❌ Direktori tidak ditemukan: `{target}`")
                else:
                    self.state_store.update(cid, workdir=str(target))
                    await message.reply(f"✅ Workdir channel diset ke `{target}`.")
            return True
        if cmd == "resume":
            if not arg:
                await message.reply("❌ Pakai: `!resume <thread_id>`")
            else:
                await message.reply(self._resume_session(cid, arg))
            return True
        return False

    async def _collect_cross_channel_context(
        self, message: discord.Message, prompt_text: str
    ) -> str:
        ref_ids = extract_channel_mentions(
            prompt_text, exclude_channel_id=message.channel.id
        )
        if not ref_ids:
            return ""
        blocks: list[str] = []
        for target_id in ref_ids:
            ch = self.get_channel(target_id)
            if ch is None or not hasattr(ch, "history"):
                continue
            msgs: list[tuple[str, str]] = []
            try:
                async for m in ch.history(limit=self.config.cross_channel_history_limit):
                    if m.content:
                        msgs.append((m.author.display_name, m.content))
            except discord.DiscordException:
                continue
            msgs.reverse()
            ch_name = getattr(ch, "name", str(target_id))
            st = self.state_store.get(target_id)
            blocks.append(
                format_referenced_channel_block(
                    ch_name, target_id, msgs, thread_id=st.thread_id
                )
            )
        if not blocks:
            return ""
        return "[Cross-Channel Context]\n" + "\n\n".join(blocks) + "\n[End Cross-Channel Context]"

    async def _collect_backfill(self, message: discord.Message) -> str:
        limit = self.config.mention_backfill_limit
        if limit <= 0 or _is_dm_channel(message.channel):
            return ""
        msgs: list[tuple[str, str]] = []
        try:
            async for m in message.channel.history(limit=limit, before=message):
                if m.content:
                    msgs.append((m.author.display_name, m.content))
        except discord.DiscordException:
            return ""
        msgs.reverse()
        ch_name = getattr(message.channel, "name", str(message.channel.id))
        return format_channel_backfill_block(ch_name, msgs)

    async def _download_attachments(
        self, message: discord.Message, workdir: Path
    ) -> tuple[list[Path], list[Path]]:
        """Download message attachments into workdir/.gateway_uploads/.

        Returns `(image_paths, other_file_paths)`.
        """
        if not message.attachments:
            return [], []
        upload_dir = workdir / ".gateway_uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        images: list[Path] = []
        others: list[Path] = []
        for att in message.attachments:
            safe_name = f"{message.id}_{_sanitize_filename(att.filename)}"
            dest = upload_dir / safe_name
            try:
                await att.save(dest)
            except discord.DiscordException:
                continue
            if dest.suffix.lower() in _IMAGE_EXTS:
                images.append(dest)
            else:
                others.append(dest)
        return images, others

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None or message.author.bot:
            return

        if not self._is_authorized_context(message.author.id, message.channel):
            return

        is_dm = _is_dm_channel(message.channel)
        me_member = message.guild.me if message.guild else None
        bot_role_mentioned = bool(
            me_member is not None
            and any(r.managed and r in me_member.roles for r in message.role_mentions)
        )
        self_mentioned = (self.user in message.mentions) or bot_role_mentioned
        other_bot_mentioned = any(m.bot and m.id != self.user.id for m in message.mentions)
        parent_id_raw = getattr(message.channel, "parent_id", None)
        parent_id = int(parent_id_raw) if parent_id_raw is not None else None
        guild_id = message.guild.id if message.guild else None

        if not self.config.should_respond_to_message(
            is_dm=is_dm,
            self_mentioned=self_mentioned,
            other_bot_mentioned=other_bot_mentioned,
            guild_id=guild_id,
            channel_id=message.channel.id,
            parent_channel_id=parent_id,
        ):
            return

        content = strip_bot_mention(message.content or "", self.user.id)
        if not content and not message.attachments:
            return

        if await self._handle_prefix_command(message, content):
            return

        cid = message.channel.id
        if self.runner.is_running(cid):
            await message.reply("⏳ Codex masih jalan di channel ini. Kirim `!stop` kalau mau batalin.")
            return

        with self._turns.reserve(cid):
            await self._run_message(message, content, self_mentioned and not is_dm)

    async def _run_message(self, message: discord.Message, content: str, backfill_needed: bool) -> None:
        cid = message.channel.id
        workdir = self._effective_workdir(cid)
        images, other_files = await self._download_attachments(message, workdir)

        prompt_parts: list[str] = []
        st = self.state_store.get(cid)
        if st.thread_id is None:
            hermes_ctx = build_hermes_context_block(self.config)
            if hermes_ctx:
                prompt_parts.append(hermes_ctx)

        if backfill_needed:
            backfill = await self._collect_backfill(message)
            if backfill:
                prompt_parts.append(backfill)

        cross_ctx = await self._collect_cross_channel_context(message, content)
        if cross_ctx:
            prompt_parts.append(cross_ctx)

        if other_files:
            file_lines = "\n".join(f"- {p}" for p in other_files)
            prompt_parts.append(f"[Attached files saved locally]\n{file_lines}")

        prompt_parts.append(content or "Analisa gambar yang dilampirkan.")
        full_prompt = "\n\n".join(prompt_parts)

        status_msg = await message.reply("⏳ Codex mikir dulu...")
        last_edit = time.monotonic()
        edit_lock = asyncio.Lock()

        async def _on_progress(preview_text: str, status_line: str) -> None:
            nonlocal last_edit
            now = time.monotonic()
            if (now - last_edit) < self.config.stream_edit_interval:
                return
            async with edit_lock:
                if (time.monotonic() - last_edit) < self.config.stream_edit_interval:
                    return
                formatted = format_streaming_preview(preview_text, status_line)
                try:
                    await status_msg.edit(content=formatted)
                    last_edit = time.monotonic()
                except discord.DiscordException:
                    pass

        try:
            async with message.channel.typing():
                result = await self.runner.run_prompt(
                    cid,
                    full_prompt,
                    workdir=workdir,
                    thread_id=st.thread_id,
                    sandbox=self._effective_sandbox(cid),
                    approval_policy=self.config.default_approval_policy,
                    model=self._effective_model(cid),
                    effort=self._effective_effort(cid),
                    skip_git_check=self.config.skip_git_check,
                    timeout_seconds=self.config.timeout_seconds,
                    images=images,
                    extra_dirs=hermes_extra_dirs(self.config),
                    on_progress=_on_progress,
                )
        except (OSError, ValueError, discord.DiscordException) as exc:
            result = CodexRunResult(response="", error=str(exc), exit_code=1)

        if result.cancelled:
            await self._finish_message(message, status_msg, "🛑 Dibatalkan.")
            return

        self.state_store.update(
            cid,
            thread_id=result.thread_id or st.thread_id,
            last_usage=result.usage or st.last_usage,
            last_context_tokens=(
                result.context_tokens if result.context_tokens is not None else st.last_context_tokens
            ),
        )

        if result.error or result.exit_code:
            error = result.error or f"Codex berhenti dengan kode {result.exit_code}"
            text = f"❌ **Codex gagal**\n{error}"
            if result.response:
                text += f"\n\n**Hasil sementara**\n{result.response}"
            await self._finish_message(message, status_msg, text)
            return

        cleaned_text, media_paths, media_warnings = extract_media_attachments(
            result.response, workdir=workdir
        )
        if media_warnings:
            cleaned_text = (cleaned_text + "\n\n" + "\n".join(media_warnings)).strip()

        if (
            self.config.context_warn_threshold > 0
            and result.context_tokens is not None
            and result.context_tokens >= self.config.context_warn_threshold
        ):
            cleaned_text += (
                f"\n\n⚠️ *Context udah ~{result.context_tokens:,} token. "
                "Pakai `/new` kalau mau mulai sesi bersih.*"
            )

        await self._finish_message(message, status_msg, cleaned_text)
        if media_paths:
            files = [discord.File(str(p)) for p in media_paths]
            await message.channel.send(files=files)

    async def _finish_message(
        self, message: discord.Message, status_msg: discord.Message, text: str
    ) -> None:
        chunks = split_message(text)
        try:
            await status_msg.edit(content=chunks[0])
        except discord.DiscordException:
            await message.channel.send(chunks[0])

        for extra_chunk in chunks[1:]:
            await message.channel.send(extra_chunk)
