# ShellBreaker

[简体中文](README.md) · **English**

ShellBreaker is a batch archive extractor for Windows. It **unpacks nested archives layer by layer** and recognizes archives disguised as `.mp4` or `.jpg` files, as well as archives appended to images or videos.

Drop in multiple files or an entire folder. ShellBreaker groups the parts of each split archive, checks for missing parts, and extracts each set starting with the first volume. For encrypted archives, it looks for password hints in filenames and text files in the same folder, then tries frequently used passwords first. Each task gets its own output folder, and the original archives are kept by default.

**[Download for Windows](https://github.com/woachy/ShellBreaker/releases/latest)** · [Changelog (Chinese)](CHANGELOG.md) · [Report an issue](https://github.com/woachy/ShellBreaker/issues)

Portable, with 7-Zip built in. ShellBreaker can also use WinRAR or Bandizip if installed.

**The app currently uses Simplified Chinese.** This guide includes the Chinese labels you'll see on screen.

![Task list showing a split archive, an encrypted archive on its second layer, and a renamed archive](docs/screenshots/tasks_preview.png)

## Quick start

1. Download `ShellBreaker.exe` from **Assets** on the release page and run it from a writable folder. If you choose the ZIP, extract it first.
2. Drag files or a folder into the window. Extraction starts automatically by default. For a split archive, keep all parts in the same folder and drag in just the first one.
3. Double-click a successful task (成功) to locate its output. By default, each task gets a separate folder next to the archive. Folder names are numbered if needed, and **the original archives are kept**.

> **Trying a small archive?** Drag the file itself into the window. Folder scans skip files smaller than **50 MB** by default. To remove the limit, go to Settings (设置) → Performance & filters (性能与过滤) and set the minimum file size (最小解压文件大小) to `0`.

## Batch extraction

| What you see | What ShellBreaker does |
| --- | --- |
| `photos.7z.002` shows as skipped (已跳过) | Extraction starts from the first volume and reads the whole set. If ShellBreaker detects a gap, it lists the missing volume numbers. |
| An archive contains another archive | Green blocks beside the progress bar track the layers. Choose how many layers to unpack before pausing for confirmation. Extraction stops when ShellBreaker recognizes a game or application folder. |
| An archive has a `.jpg` or `.mp4` extension | ShellBreaker checks the contents. It can also detect archives appended to images or videos. |
| Each archive needs a different password | ShellBreaker checks filenames and nearby text files for hints, prioritizes frequently used passwords, and remembers new ones that work. In 密码库 you can search, hide passwords, or import them from a TXT file or the clipboard. |
| One task needs a different engine or output folder | Turn off auto-start (拖入后自动开始解压) before adding files. Hover over the pending task and select **⋯** to change its settings. After the scan, click **确认开始** to start the batch. |

Enable **folder monitoring** (监听文件夹自动解压) to process new downloads as they arrive. ShellBreaker waits for files to stabilize and ignores files already present when monitoring starts. Watched files bypass manual confirmation and the 50 MB limit. Both folder scans and monitoring skip file symlinks.

## Original files and local data

- Each task uses a separate temporary folder. After successful extraction, you can have ShellBreaker recycle or permanently delete the originals. It keeps them if the task fails, is canceled, produces incomplete output, or detects changes to the volume set before cleanup.
- ShellBreaker skips `.exe`, `.msi`, and `.apk` files by default. It never automatically deletes these files, even if you manually queue one (纳入待解压).
- Settings, history, and saved passwords live in `data/` next to the executable. **Passwords are stored locally in plain text.** Leave out `data/` and `logs/` when sharing the app or reporting an issue.

## Useful controls

- **Review tasks.** Double-click a failed, skipped, or canceled task for details. Stop all (全部中止) also stops scanning. Use History (历史记录) to search, locate files, or extract again.
- **Find a setting.** Press `Ctrl+G` in Settings (设置) to jump to a section. As you scroll, use the floating controls at the top right to switch sections or return to the top.
- **Choose an engine.** If detection fails, go to 设置 → 引擎 and select `WinRAR.exe`, `bz.exe`, or `bc.exe`. Selecting `Bandizip.exe` also works if the command-line tool is in the same folder.
- **Filter promotional files.** Under 设置 → 清理与安全, adjust the filter rules to exclude files such as website shortcuts.
- **Update.** Go to 设置 → 关于与更新 → 检查更新 to update the portable app and keep your data.

If security software flags a download, check the release source and `SHA256SUMS.txt`. If the alert remains unexplained, keep the alert details and don't run the file.

<details>
<summary>Appearance settings · Seven themes and custom wallpapers</summary>

Choose a light, dark, or Monet theme. You can also pick colors from your desktop wallpaper or a local image and adjust the background overlay.

![Appearance settings with theme choices, wallpaper selection, and overlay controls](docs/screenshots/settings_appearance.png)

</details>

## Run from source

On Windows, install Python 3.10 or later (3.12 recommended), then run these commands from the repository root.

```powershell
python -m pip install -r requirements.txt
python main.py
```

[Development and testing (Chinese)](docs/DEVELOPMENT.md) · [MIT license](LICENSE) · [Bundled 7-Zip license](assets/bin/License.txt)
