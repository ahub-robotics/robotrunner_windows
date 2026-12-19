# Catálogo de herramientas de sistema

Generado desde los registros reales de `toolset/system/tools/`. Todos los nombres usan el prefijo `system_`.

La disponibilidad depende del equipo. Consulta `system_capabilities` para obtener motivos y esquemas actuales.

Total: **256 herramientas en 38 grupos**.

## Capabilities

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_capabilities` | No | Discover available tools and precise missing-backend reasons; optionally inspect argument schemas. |
| `system_activate_tool_groups` | No | Select groups visible on the next model turn, up to 96 tools. Capabilities stays visible; executor availability is unchanged. |
| `system_system_info` | No | Inspect OS, architecture, Python runtime and the actual local user. |
| `system_health_check` | No | Check working directory, available disk bytes and configured limits without modifying the host. |
| `system_check_requirements` | No | Check named executables, top-level Python modules and required paths without installing anything. |
| `system_resolve_executable` | No | Resolve an executable against the executor environment PATH. |
| `system_resource_usage` | No | Read CPU/load and disk use; include memory metrics if psutil is installed. |

## Context

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_get_context` | No | Return base/working/state directories and limits, not secret environment values. |
| `system_get_working_directory` | No | Read this executor's working directory; independent of process-wide cwd. |
| `system_set_working_directory` | Sí | Set the working directory for subsequent tools and child processes; do not call global chdir. |
| `system_get_environment` | No | Inspect selected session variables. Credential-like values are masked; use credential references in consumers. |
| `system_set_environment` | Sí | Update only this executor's child-process environment; never persist machine-wide environment changes. |
| `system_remove_environment` | Sí | Remove named variables from the executor environment only. |
| `system_get_locale` | No | Inspect effective Python locale and text encoding without changing process-global locale. |
| `system_get_clock` | No | Get timezone-aware current time using an IANA timezone, e.g. Europe/Madrid. |

## Paths

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_resolve_path` | No | Resolve a local path and inspect it, its parent and the actual runtime base. No environment/shell expansion. |
| `system_normalize_path` | No | Normalize a host path lexically without following symbolic links. |
| `system_join_path` | No | Join path components; absolute subsequent components reset the preceding prefix. |
| `system_split_path` | No | Return path anchor, parent, filename, stem, suffixes and components. |
| `system_relative_path` | No | Calculate a relative path, including parent components when needed. |
| `system_validate_path` | No | Check path component syntax; filesystem permissions/length support are determined by actual operations. |
| `system_sanitize_filename` | No | Produce a portable filename, replacing reserved characters and normalizing Unicode to NFC. |
| `system_unique_path` | No | Suggest a currently unused filename; the later create operation must still enforce collision policy. |
| `system_known_folder` | No | Resolve a runtime user's known folder and report whether it exists; never create guessed directories. |
| `system_compare_paths` | No | Compare lexical paths, resolved paths and filesystem identity when both exist. |

## Discovery

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_path_exists` | No | Check target existence and distinguish a broken symlink from an absent path. |
| `system_path_info` | No | Inspect file type, size, timestamps, inode and symlink target. |
| `system_list_directory` | No | List immediate children in stable lexical order, paginated with next_offset. |
| `system_walk_directory` | No | Inspect a bounded directory tree without following symlinks by default. Depth is an explicit selection boundary. |
| `system_directory_size` | No | Count regular-file bytes in a bounded tree, excluding symlink targets and duplicate hardlinks. |
| `system_find_files` | No | Find entries by glob filename, type, size and modification timestamps; paginate using next_offset. |
| `system_find_latest_file` | No | Return the most recently modified matching entry, or null if no entry matches. |
| `system_detect_file_type` | No | Inspect common file signatures and extension MIME hints; a hint is not format validation. |

## Files

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_copy_file` | Sí | Copy a file through a sibling temporary, with collision policy, optional metadata and SHA-256 verification. |
| `system_move_file` | Sí | Move a file; cross-volume moves copy, verify and then delete the source. Partial effects are possible on failure. |
| `system_rename_file` | Sí | Rename a file within its parent directory; use move_file for another parent. |
| `system_replace_file` | Sí | Replace destination bytes atomically with a verified copy of source; retain the source file. |
| `system_create_file` | Sí | Create a bounded text or empty file; parents must already exist and overwriting is explicit. |
| `system_touch_file` | Sí | Update a regular file's timestamps, optionally creating an empty file; reject symlink targets. |
| `system_delete_file` | Sí | Permanently delete a file or the symlink itself; never follow a link to remove its target. |
| `system_split_file` | Sí | Split a file into ordered byte parts with hashes, without reading the whole file into memory. |
| `system_join_files` | Sí | Concatenate binary parts in supplied order and optionally verify the assembled SHA-256 before publication. |

## Directories

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_create_directory` | Sí | Create a directory; recursive parent creation and acceptance of existing directories are explicit. |
| `system_copy_directory` | Sí | Copy a bounded tree preserving symlinks. overwrite merges by relative path and retains unrelated destination files. |
| `system_move_directory` | Sí | Move a directory to an absent destination; cross-volume copies are verified before removing the source. |
| `system_rename_directory` | Sí | Rename a directory within one parent; existing destinations are not overwritten. |
| `system_compare_directories` | No | Compare relative entries and file SHA-256 (or size+mtime); symlinks compare their target strings. |
| `system_sync_directory` | Sí | Preview or apply one-way synchronization. Extra destination entries are deleted only with delete_extra=true. |
| `system_remove_directory` | Sí | Remove an empty directory, or a bounded tree when recursive=true. Symlinks require delete_file. |
| `system_empty_directory` | Sí | Remove directory contents and keep the root. Nonempty nested directories require recursive=true. |

## Metadata

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_read_link` | No | Read the stored symlink target without requiring the target to exist. |
| `system_create_symlink` | Sí | Create a symbolic link to the resolved source; destination must not exist. |
| `system_create_hardlink` | Sí | Create a same-filesystem hardlink to a regular file; never duplicate or follow a symlink implicitly. |
| `system_get_file_attributes` | No | Read stat metadata and native file flags when exposed by Python. |
| `system_set_file_attributes` | Sí | Set native BSD/macOS file flags numerically without following the final symlink. |
| `system_set_file_times` | Sí | Set modification/access epoch timestamps, without following the final symbolic link. |

## Content

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_read_text` | No | Read a complete text file within the read limit; strict decoding never silently drops bytes. |
| `system_read_bytes` | No | Read a bounded byte page, returning base64 and the next byte offset. |
| `system_read_lines` | No | Read a bounded page of lines; offsets count physical lines including blank ones. |
| `system_tail_file` | No | Read final lines from a bounded byte window; supports UTF-8 and single-byte encodings. |
| `system_write_text` | Sí | Atomically write text; an existing target requires overwrite=True. |
| `system_write_bytes` | Sí | Atomically write strictly validated base64 bytes. |
| `system_append_text` | Sí | Atomically append encoded text, preserving existing bytes; total file size is bounded. |
| `system_find_in_files` | No | Find literal text in bounded regular files; report skipped files and incomplete searches explicitly. |
| `system_replace_in_file` | Sí | Replace literal text atomically, optionally requiring an exact occurrence count. |
| `system_patch_file` | Sí | Apply ordered exact-text replacements with expected counts; publish only if every replacement validates. |
| `system_detect_encoding` | No | Detect Unicode BOM or validate sampled UTF-8; other encodings are reported as unknown, never guessed. |
| `system_convert_encoding` | Sí | Strictly transcode a bounded text file into an explicitly chosen destination. |
| `system_inspect_encoding` | No | Inspect Unicode encoding evidence and sampled line endings without guessing legacy encodings. |
| `system_normalize_line_endings` | Sí | Atomically normalize CRLF/LF/CR line endings without adding or removing a final line ending. |

## Structured data

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_read_json` | No | Read bounded JSON, rejecting duplicate keys and non-finite numbers. |
| `system_write_json` | Sí | Atomically serialize finite JSON values as UTF-8. |
| `system_query_json` | No | Select a JSON value with JSON Pointer, preserving escaped slash and tilde keys. |
| `system_patch_json` | Sí | Atomically apply JSON Patch add/remove/replace/test; copy/move and removing the document root are unsupported. |
| `system_read_jsonl` | No | Read a page of nonblank JSONL records from a bounded file; invalid lines fail with their line number. |
| `system_write_jsonl` | Sí | Atomically write JSONL records; each record occupies one line. |
| `system_append_jsonl` | Sí | Atomically append records to a JSONL file, serialized by the tool (one valid line each); never hand-write JSON text. |
| `system_read_csv` | No | Read a bounded CSV page as strings; preserve empty cells, leading zeros and duplicate headers. |
| `system_write_csv` | Sí | Write scalar CSV rows without interpreting formulas or changing identifier strings. |
| `system_read_xml` | No | Read bounded XML as a node tree or ElementTree XPath matches; DTDs and entity declarations are rejected. |
| `system_write_xml` | Sí | Serialize an explicit XML node tree with escaped text and attribute values. |
| `system_read_config` | No | Read INI, TOML, strict JSON or safe YAML (optional PyYAML); report format availability and reject recursive aliases. |
| `system_write_config` | Sí | Write INI/JSON, or optional YAML/TOML atomically; comments and original formatting are not preserved. |
| `system_render_template` | Sí | Render $name/${name} placeholders with string.Template; missing names fail and no code is evaluated. |

## Integrity

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_hash_file` | No | Compute a streaming file checksum and reject files observed changing during the read. |
| `system_verify_hash` | No | Compare an expected hexadecimal checksum with the current file contents. |
| `system_compare_files` | No | Compare complete byte contents in chunks, reporting the first differing byte when sizes match. |
| `system_find_duplicates` | No | Find equal-size files with matching SHA-256; symlinks are skipped and traversal/read budgets are bounded. |
| `system_validate_file` | No | Validate regular-file existence, size, suffix and optional SHA-256; report each explicit check. |
| `system_create_manifest` | Sí | Create a checksum manifest for regular files; exclude runtime state and the manifest itself, and reject links. |
| `system_verify_manifest` | No | Verify manifest paths, sizes and checksums; reject traversal and links and report missing/changed files. |
| `system_validate_schema` | No | Validate a bounded JSON file with JSON Schema 2020-12; external schema references are rejected. |

## Archives

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_archive` | No | Inspect ZIP/TAR members without extracting; enforce member and expanded-size limits. |
| `system_create_archive` | Sí | Create ZIP/TAR from regular files and directories; root names are retained and links are rejected. |
| `system_extract_archive` | Sí | Validate and extract ZIP/TAR into a new directory; reject links, traversal, collisions and excessive expansion. |
| `system_test_archive` | No | Read every regular ZIP/TAR member and verify decompression/ZIP CRC within limits; reject unsafe members. |
| `system_compress_file` | Sí | Stream a regular file into gzip, bz2 or xz with bounded source and output sizes. |
| `system_decompress_file` | Sí | Stream gzip, bz2 or xz into a separate file; stop before exceeding max_archive_bytes. |

## Backups

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_create_temp_file` | Sí | Create a unique empty temporary file and track ownership in this executor. |
| `system_create_temp_directory` | Sí | Create a unique temporary directory and optionally remove its contents when this executor closes. |
| `system_cleanup_temp` | Sí | Preview or remove only temporary resources created by this executor; replaced resources are never deleted. |
| `system_cleanup_by_retention` | Sí | Preview or delete regular files older than a cutoff; never remove directories, links or executor state files. |
| `system_backup_path` | Sí | Back up a file/directory as ZIP with a checksum sidecar; links are rejected and metadata preservation is not guaranteed. |
| `system_list_backups` | No | List persistent backup records created by this executor state directory, including custom archive destinations. |
| `system_verify_backup` | No | Verify a backup sidecar, archive checksum and optionally every compressed member without restoring files. |
| `system_restore_backup` | Sí | Verify a backup sidecar and archive, then restore to an explicit path; existing directories are never merged/replaced. |

## Waits

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_wait_for_path` | No | Wait with a deadline for path creation, disappearance, a file or a directory. |
| `system_wait_for_file_stable` | No | Observe stable file identity/size/mtime, optionally requiring a producer marker and SHA-256. Stability alone does not prove completion. |
| `system_wait_for_file_access` | No | Wait until opening an existing file succeeds without truncation; this does not reserve it or prove another app released every lock. |
| `system_wait_for_content` | No | Wait for literal text in a bounded file; oversized files require a narrower producer output. |

## Watches

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_watch_start` | Sí | Start a durable polling watch. Events are observed differences between polls, not a complete OS event stream. |
| `system_watch_events` | Sí | Poll current state and read changes after a cursor. Reports cursor expiry instead of silently losing retained events. |
| `system_watch_stop` | Sí | Stop a watch while retaining already observed events for cursor reads. |

## Coordination

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_lock_acquire` | Sí | Acquire a cooperative lease shared by executors with the same state_dir. Does not lock out unrelated applications. |
| `system_lock_status` | No | Inspect lease ownership and expiration without renewing it. |
| `system_lock_renew` | Sí | Renew only the caller's unexpired lease; an expired lease must be acquired again. |
| `system_lock_release` | Sí | Release only a matching lease token; never clear a newer owner's lease. |
| `system_claim_file` | Sí | Claim a regular file by an atomic same-filesystem rename into a unique work name, with a durable claim record. |
| `system_release_file` | Sí | Return a claimed file to its original absent path; retain changes made while claimed. |
| `system_quarantine_file` | Sí | Move a problematic input to a uniquely named quarantine file and persist its reason. |

## Operations

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_plan_file_operations` | Sí | Persist explicit independent file operations and observed source/destination fingerprints before execution. |
| `system_inspect_file_plan` | No | Read a persisted batch's selected paths, preconditions and item states with pagination. |
| `system_execute_file_plan` | Sí | Execute a prepared file batch, optionally in a background worker; failures retain per-item results and are never rolled back implicitly. |
| `system_operation_status` | No | Read durable batch progress; a running state after a crash requires reconciliation. |
| `system_cancel_operation` | Sí | Request cancellation between file operations; an in-progress copy is allowed to finish publication. |
| `system_operation_results` | No | Read per-file batch effects and errors, including completed items in a failed batch. |
| `system_reconcile_operation` | Sí | Reconcile an interrupted batch by reading actual resources. Resume only provably unchanged operations; ambiguous effects stay failed. |

## Commands

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_start_job` | Sí | Start a bounded background command without shell interpretation; deadline also applies while idle. |
| `system_run_command` | Sí | Run argv without a shell, wait for completion, and return bounded stdout/stderr; nonzero exit is an error. |
| `system_run_script` | Sí | Execute an existing script with an explicit interpreter argv; default interpreter is this Python runtime. |

## Jobs

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_job_status` | No | Observe background job status, exit code and captured-byte counts; jobs are session-local. |
| `system_read_job_output` | No | Read a byte-offset page from bounded retained stdout or stderr; report truncation explicitly. |
| `system_write_job_input` | Sí | Write up to 4096 bytes to a live job stdin and optionally send EOF; larger input belongs in start_job.stdin. |
| `system_wait_job` | No | Wait up to timeout for a job; a wait timeout leaves it running until its own deadline or cancellation. |
| `system_cancel_job` | Sí | Cancel a job; on POSIX terminate its process group. Cancellation does not undo completed effects. |
| `system_list_jobs` | No | List retained jobs for this executor; at most 64 jobs are retained, evicting oldest completed jobs. |

## Processes

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_processes` | No | List OS processes with identity timestamps, paginated; requires psutil and respects OS visibility. |
| `system_find_processes` | No | Find processes by a case-insensitive literal name or command substring; requires psutil. |
| `system_find_process` | No | Find processes by a case-insensitive literal name or command substring; requires psutil. |
| `system_process_info` | No | Inspect a process and optionally verify its creation timestamp to detect PID reuse. |
| `system_process_tree` | No | Inspect a root process and its current descendants, with per-process identity timestamps. |
| `system_wait_process` | No | Wait for an identified OS process to exit without terminating it. |
| `system_terminate_process` | Sí | Terminate a process identified by PID and creation time; force uses kill. Does not undo effects. |
| `system_terminate_process_tree` | Sí | Terminate an identified root and its current descendants through psutil on Windows/POSIX; report survivors. |

## Network

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_network_info` | No | Inspect hostname, interface addresses when psutil is available, and configured proxy variable names. |
| `system_resolve_host` | No | Resolve IPv4/IPv6 addresses with a bounded caller wait; timed-out OS DNS queries cannot be cancelled. |
| `system_check_connection` | No | Attempt one TCP connection, close it immediately, and report connectivity and latency. |
| `system_wait_for_connection` | No | Poll TCP connectivity until available or the deadline; only connection probes are repeated. |
| `system_inspect_tls_certificate` | No | Inspect a TLS peer certificate and negotiated protocol; certificate verification is enabled by default. |

## HTTP

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_http_request` | Sí | Make one HTTP request without automatic retries; return a bounded body and structured HTTP failures. |
| `system_download_file` | Sí | Stream an HTTP download to an atomic local destination. resume=true retains partials and validates ETag/Range before appending. |
| `system_upload_file` | Sí | Upload a local file using raw PUT/POST/PATCH or multipart; bounded response, no automatic retries or redirects. |

## Remote

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_remote_backends` | No | List concrete remote backends, their optional dependencies and capabilities without opening connections. |
| `system_remote_connect` | Sí | Connect to SSH/SFTP, explicit FTPS, HTTPS WebDAV or S3. Credentials are references; SSH host keys must already be trusted. |
| `system_remote_list` | No | List remote files or an S3 prefix with bounded results; offsets apply to the current listing. |
| `system_remote_stat` | No | Inspect remote file/object metadata using the connected backend's native semantics. |
| `system_remote_read` | No | Read a bounded remote byte range as text or base64; FTPS supports ranges only when the remaining file fits. |
| `system_remote_write` | Sí | Write bounded text or base64 bytes remotely; server-specific publication and collision guarantees are returned. |
| `system_remote_mkdir` | Sí | Create one remote directory; on S3 create a trailing-slash marker object, not a real directory. |
| `system_remote_download` | Sí | Download a remote file to an atomic local destination and optionally verify SHA-256 before publication. |
| `system_remote_upload` | Sí | Upload a bounded local file with explicit collision policy and backend-specific publication guarantees. |
| `system_remote_rename` | Sí | Rename within a remote backend; S3 explicitly rejects rename because it has no atomic rename operation. |
| `system_remote_delete` | Sí | Delete one remote file/object or supported empty directory; no implicit recursive prefix or collection deletion. |
| `system_remote_close` | Sí | Close a remote session and its local SSH channels; remote process termination is not guaranteed. |

## RemoteJobs

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_remote_start_job` | Sí | Start bounded SSH argv, quoted for a POSIX remote shell. Timeout closes the channel but may leave remote effects/processes. |
| `system_remote_run_command` | Sí | Run SSH argv using POSIX shell quoting; nonzero exit and unconfirmed timeout are errors, with bounded output evidence. |
| `system_remote_job_status` | No | Observe SSH job status and whether a remote exit status has actually been received. |
| `system_remote_job_output` | No | Read a byte-offset page of bounded captured output from an SSH job. |
| `system_remote_cancel_job` | Sí | Close an SSH job channel; explicitly does not guarantee that its remote process terminated. |

## Permissions and ownership

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_check_access` | No | Check current-user access to a path; the result is advisory. |
| `system_get_permissions` | No | Read POSIX permission bits and numeric ownership. |
| `system_set_permissions` | Sí | Set octal POSIX permissions on one explicit non-symlink path. |
| `system_get_owner` | No | Read the actual owner and group of a path. |
| `system_set_owner` | Sí | Change owner/group using existing account privileges; does not elevate. |
| `system_get_acl` | No | Read native access-control entries using icacls, ls or getfacl. |
| `system_set_acl` | Sí | Add or remove one native ACL entry on an explicit path. |
| `system_get_extended_attributes` | No | Read extended attributes as base64, with bounded total data. |
| `system_set_extended_attribute` | Sí | Write or remove one extended attribute; binary content uses base64. |

## Recoverable trash

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_trash_file` | Sí | Move a file or directory to the agent's durable trash and return its recovery ID. |
| `system_list_trash` | No | List the agent trash, including original paths and recovery availability; not the OS recycle bin. |
| `system_restore_from_trash` | Sí | Restore one agent-trash item to its original or explicit path without overwriting. |
| `system_purge_trash_item` | Sí | Permanently delete one explicitly identified item from agent trash. |

## Disks and shares

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_disks` | No | List native disk devices using diskutil, lsblk or Windows CIM. |
| `system_disk_usage` | No | Read total, used and free bytes for the filesystem containing a path. |
| `system_list_mounts` | No | List mounted filesystems and network volumes observed by the OS. |
| `system_mount_share` | Sí | Mount a POSIX share/device using existing privileges and OS-configured credentials. |
| `system_unmount_share` | Sí | Unmount one explicit POSIX mount point; never forces busy unmounts. |
| `system_share_status` | No | Check existence, mount state, read access and disk capacity for a mount path. |

## Applications

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_applications` | No | List applications registered in native desktop application locations. |
| `system_application_status` | No | Find running processes by exact application/process name. |
| `system_open_application` | Sí | Launch a named application with literal arguments; does not certify its UI is ready. |
| `system_open_file` | Sí | Open an existing file using its default desktop application. |
| `system_open_url` | Sí | Open an HTTP, HTTPS or mailto URL with its registered desktop application. |
| `system_close_application` | Sí | Request termination of one explicit PID; optional force sends a hard termination. |
| `system_get_file_association` | No | Read file association using macOS duti or Linux xdg-mime. |
| `system_set_file_association` | Sí | Set file association using macOS duti or Linux xdg-mime. |

## Clipboard

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_clipboard_read` | No | Read text from the current desktop clipboard; requires an accessible GUI session. |
| `system_clipboard_write` | Sí | Write literal UTF-8 text to the current desktop clipboard. |
| `system_clipboard_clear` | Sí | Clear the current text clipboard by writing an empty value. |
| `system_clipboard_formats` | No | Inspect native formats currently present in the desktop clipboard; read/write tools handle text. |

## Services

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_services` | No | List services in the selected native user or system domain. |
| `system_service_status` | No | Read actual service-controller state for one native service. |
| `system_start_service` | Sí | Request native service start using current privileges. |
| `system_stop_service` | Sí | Request native service stop; macOS sends SIGTERM and KeepAlive may restart it. |
| `system_restart_service` | Sí | Restart an existing native service through its service controller. |
| `system_read_service_logs` | No | Read bounded recent service logs; macOS filters by process name, which may differ from launchd label. |

## Scheduled jobs

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_scheduled_jobs` | No | List agent-managed macOS LaunchAgents; excludes schedules created by other applications. |
| `system_get_scheduled_job` | No | Read one managed launchd schedule and its actual loaded state. |
| `system_create_scheduled_job` | Sí | Create and load a persistent macOS user LaunchAgent with interval or calendar schedule. |
| `system_update_scheduled_job` | Sí | Unload and replace one managed macOS schedule; reports partial state if reload fails. |
| `system_delete_scheduled_job` | Sí | Unload and remove one explicitly named agent-managed macOS schedule. |
| `system_run_scheduled_job` | Sí | Request an immediate run of an existing managed macOS schedule. |

## Printing

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_printers` | No | List printers and default destination using CUPS lpstat. |
| `system_printer_status` | No | Read the native status of one CUPS printer. |
| `system_print_file` | Sí | Submit an existing printable file to CUPS; submission does not certify physical printing. |
| `system_list_print_jobs` | No | List pending or retained CUPS print jobs, optionally for one printer. |
| `system_print_job_status` | No | Inspect an exact CUPS job ID in retained job history. |
| `system_cancel_print_job` | Sí | Cancel one explicitly identified CUPS print job. |

## Windows registry

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_registry_list` | No | Enumerate immediate subkeys and values in one Windows registry key. |
| `system_registry_read` | No | Read one typed registry value; binary data is returned as base64. |
| `system_registry_write` | Sí | Create or replace one typed Windows registry value. |
| `system_registry_delete` | Sí | Delete one registry value or an empty subkey; never recursively deletes a hive. |
| `system_registry_export` | Sí | Export one registry subtree atomically to a .reg file. |
| `system_registry_import` | Sí | Import an explicit .reg file using reg.exe; may modify multiple keys and may partially succeed. |

## Session and power

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_session_info` | No | Read operating-system, account and desktop-session identifiers without exposing the full environment. |
| `system_power_status` | No | Read observed battery/power-supply state from the native system. |
| `system_prevent_sleep` | Sí | Start an owned, time-limited native sleep inhibitor on macOS or Linux. |
| `system_allow_sleep` | Sí | Release one sleep inhibitor created by this executor. |
| `system_lock_session` | Sí | Request the operating system to lock the interactive desktop session. |
| `system_schedule_restart` | Sí | Schedule a machine restart after explicit minutes using current privileges; zero means immediate. |
| `system_cancel_restart` | Sí | Cancel the OS pending shutdown/restart; native cancellation applies to the system-wide pending request. |
| `system_schedule_shutdown` | Sí | Schedule machine shutdown after explicit minutes using current privileges; zero means immediate. |
| `system_cancel_shutdown` | Sí | Cancel the OS pending shutdown/restart; native cancellation applies to the system-wide pending request. |

## System diagnostics

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_read_system_events` | No | Read a bounded recent window of native system events. |
| `system_find_system_events` | No | Find a literal message substring within a bounded recent system-event window. |
| `system_inspect_file_handles` | No | Inspect open file handles for an explicit file and/or PID using lsof. |
| `system_collect_diagnostics` | No | Collect session, disk, power and tool-availability diagnostics without reading environment secrets. |

## Credentials

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_credential_refs` | No | List tracked credential references without returning secret values or enumerating the entire OS vault. |
| `system_store_credential` | Sí | Copy an existing referenced secret into the OS keyring and verify storage; no secret literals are accepted. |
| `system_check_credential` | No | Check whether a credential reference can be resolved without returning its value. |
| `system_delete_credential` | Sí | Delete an exact keyring credential and verify its absence; does not mutate environment variables. |

## Cryptography and certificates

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_encrypt_file` | Sí | Encrypt a bounded file into an authenticated AES-256-GCM envelope using a referenced secret and scrypt. |
| `system_decrypt_file` | Sí | Authenticate and decrypt an RPAENC1 file; publishes no plaintext if authentication fails. |
| `system_inspect_certificate` | No | Inspect a PEM/DER X.509 certificate; does not assert trust-chain or revocation validity. |
| `system_check_certificate_expiry` | No | Check certificate validity dates and approaching expiry against current UTC time. |
| `system_sign_file` | Sí | Create a detached RSA-PSS, ECDSA or Ed25519 signature envelope using a local private key. |
| `system_verify_signature` | No | Cryptographically verify an rpa-signature-v1 envelope and actual file content using a public key or certificate. |

## Package managers

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_list_installed_packages` | No | List packages with Homebrew, pip, apt/dpkg or winget; pip targets the executor interpreter. |
| `system_package_info` | No | Inspect an exact package using the selected native package manager. |
| `system_install_package` | Sí | Install one named package with bounded execution; no implicit privilege elevation or shell. |
| `system_update_package` | Sí | Update one named package, optionally to a supported explicit version; never performs a global update. |
| `system_remove_package` | Sí | Remove one explicitly named package through its package manager without implicit elevation. |

## Data validation

| Herramienta | Modifica recursos | Función |
| --- | --- | --- |
| `system_normalize_date` | No | Normalize an explicitly formatted date without locale guessing; ambiguous interpretations fail. |
| `system_compare_dates` | No | Compare a date to an explicit reference date; is_due includes equality and never reads a moving clock. |
| `system_normalize_decimal` | No | Normalize decimal text exactly, preserving fixed scale and rejecting implicit precision loss. |
| `system_inspect_csv` | No | Inspect complete CSV metadata, BOM and actual record separators without exposing or converting its cells. |
| `system_validate_csv` | No | Validate the whole CSV against exact schema, dialect, typed strings, per-column patterns (digits-only columns inherited from reference_path) and complete ordered eligible IDs; valid=false blocks publication. |
