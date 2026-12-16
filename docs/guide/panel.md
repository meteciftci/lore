# Web panel

## Sign in and recover access

Run `lore totp setup` on the server. Import the printed enrollment URI or enter the secret manually in a TOTP app using six digits, SHA-1, and a 30-second period. Save the eight single-use recovery codes offline. Setup prints them once.

Open `http://127.0.0.1:8765/` and enter a current code on **Giriş**. A successful TOTP code cannot be replayed. Use the recovery-code link on the login page if your authenticator is unavailable. `lore totp status` reports enrollment and the number of unused codes. If you lose both the authenticator and recovery codes, run `lore totp reset --yes` from the server account. Enroll again with the new secret. Reset revokes all existing panel sessions and replaces the recovery codes.

Sessions expire after 12 hours of inactivity, with a seven-day maximum lifetime. Sign out to revoke the current session.

## Pages

The interface uses Turkish labels.

| Page | What you can do |
| --- | --- |
| Home (`/`) and Search (`/arama`) | See recent activity and search with filters. |
| Projects (`/projeler`, `/proje-detay`) | Browse project summaries, decisions, notes, tasks, and sessions. |
| All files (`/dosyalar`) | Browse the vault, manage folders, inspect incoming links, and export Markdown. |
| New note (`/yeni-not`) and Editor (`/editor`) | Create or edit Markdown with a live preview. Available actions depend on the note's location. |
| Personal memory (`/kisisel`) | Review profiles, preferences, and how pinned notes fit the context budget. |
| Knowledge and people (`/bilgi`) | Browse knowledge, solutions, and people records. |
| Tasks and daily notes (`/gorevler`) | Browse tasks and daily records. |
| Inbox, archive, trash (`/gelen-kutusu`, `/arsiv`, `/cop-kutusu`) | Review pending records, restore archived or trashed notes, or permanently delete from trash with confirmation. |
| Agents (`/ajanlar`) | Inspect agent integrations and the [last CLI update](tool-updates.md), refresh the view, or rotate the shared MCP token. |
| Settings (`/ayarlar`) | Set the time zone, context budget, search mode, and project paths. Restart the server to apply a search-mode change. |
| System (`/sistem`) | Inspect runtime and index status and download a backup. |

## Agent sessions

**Son oturumlar** on the home page shows the five most recently seen agent sessions, including **Projesiz** sessions. A project's **Oturumlar** section shows the agent, start time, last seen time, and folder relative to its mapped root. The tab count includes both registry entries and written session notes. The times reflect when Lore received session-start hooks and use the panel's time zone.

## Time zone

In **Ayarlar → Genel**, choose an IANA **Saat dilimi** and select **Kaydet**. The change applies immediately to panel timestamps, task and daily dates, and search date filters such as **Bugün**. Home shows the active zone and its current UTC offset. Choose **Sunucu saat dilimi** to follow the server again.

With JavaScript enabled, the panel can suggest a time zone reported by your browser. Select the suggestion and save to apply it. The grouped selector also works without JavaScript. On servers without IANA time zone data, leave the setting at **Sunucu saat dilimi**. Settings shows a message when named zones are unavailable. The setting affects display and panel calendar filters. Note metadata, audit logs, backup data, and MCP timestamps retain their stored formats.

## Map project folders

In **Ayarlar → Proje eşleştirmeleri**, choose **Eşleştirme ekle**. Browse from **Ev dizini**, use the breadcrumbs to move back up, and choose **Bu klasörü seç**. The selected folder supplies the initial **Proje adı**. Type any valid name or choose an existing Lore project from the suggestions. Use the arrow keys to browse suggestions, Enter to select one, and Escape to close the list. With JavaScript disabled, type the project name in the text field. The **Git** label marks repository and worktree roots.

Use **Klasörü değiştir** or **Kaldır** on a row, then choose **Kaydet** to apply your edits. The folder name appears above its parent path. Hover over either to see the full path. Existing mappings pointing outside the service user's home or to unavailable directories are marked and stay in the configuration until you change or remove them. To configure a new path outside the home directory, edit the [TOML configuration](configuration.md). If the TOML mappings change after you open Settings, reload the page before saving. Saving other settings preserves the original TOML path spellings, including relative paths, tildes, and symlinks.

The picker browses the server's filesystem with the Lore service user's permissions. It lists visible subdirectories in name order, up to 200 per page. Use **Sonraki klasörler** and **Önceki klasörler** to browse larger directories. It skips hidden directories and symbolic links. A custom systemd unit must allow the service to read and traverse the home directory. `ProtectHome=read-only` works with `ProtectSystem=strict` when Lore's data, state, and configuration write paths are allowed.

## Recover an editor draft

If the note changes on disk while you edit, the conflict banner keeps your draft in the editor. Use **Farkı gör** to compare the current file's Markdown with your draft. The comparison accepts up to 128 KiB and 1,000 lines on each side. Saving over or comparing an existing file through the editor accepts a file up to 2 MiB, including frontmatter. **Yeni not olarak kaydet** saves the current draft under a new ID, choosing a distinct filename if needed. The new note retains the draft's title, type, project, tags, visibility, and verification status. Choose **Diğer sürümü yükle** to open the current file.

The home page shows recent MCP saves. When an agent updates a note, the notification says **güncelledi** and links to the note's history section.

## Manage folders

In **Tüm dosyalar**, select a folder in the tree. **Klasörü taşı veya yeniden adlandır** accepts a new path relative to the vault, such as `projects/lore`. The destination's parent must already exist. Lore moves the whole folder with its contents and refreshes both indexes. Stored note IDs are preserved. Notes without a stored ID derive their ID from the new path. Folder moves use Linux's atomic rename operation with overwrite protection, which the filesystem must support. Path-based wikilinks may break because their targets still contain the old path.

Use **Klasörü sil** and confirm to remove an empty folder. Hidden files and empty subfolders count as contents. The vault root, built-in top-level folders, and the entire archive, review, and trash trees are protected. Use the note-level review, archive, and restore actions to change a note's workflow state.

## Remote access over SSH

Keep Lore bound to loopback on the server. On the client, forward local loopback port 8765 over SSH, then open `http://127.0.0.1:8765/` in the browser. This keeps the browser's Host and Origin consistent with the default configuration. [OpenSSH manual](https://man.openbsd.org/ssh)

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 alice@example.test
```

Lore marks panel cookies `HttpOnly` and `SameSite=Strict`. It sets `Secure` only when the application sees HTTPS. The plain-HTTP listener does not encrypt a direct connection, so a network observer could capture session cookies or bearer tokens. With the tunnel, HTTP stays on loopback at each end and SSH encrypts the forwarded traffic.

If you require a listener on a trusted subnet, configure a concrete bind address and matching allowed hosts. Limit firewall access to that subnet under a default-deny incoming policy. This example permits only TCP port 8765 to the Lore listener from the fictional subnet, assuming no broader rule allows the port. Apply it only on a host already using UFW. [Ubuntu firewall documentation](https://ubuntu.com/server/docs/security-firewall/)

```toml
[server]
host = "192.0.2.10"
port = 8765
allowed_hosts = ["192.0.2.10", "192.0.2.10:8765"]
```

```sh
sudo ufw allow proto tcp from 192.0.2.0/24 to 192.0.2.10 port 8765
sudo ufw status
```

Host and Origin checks complement the firewall. The subnet rule provides no transport encryption. Use the SSH tunnel for remote panel login.
