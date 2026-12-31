# BackupGuard web app: user guide

## Start

In a terminal, in this folder (Python 3.11 or newer):

```
pip install -r requirements.txt
python -m backupguard.lab
```

It opens http://127.0.0.1:5000 in your browser. Close the window or press Ctrl+C to stop. The app only listens on this computer. Everything except AWS S3 works offline.

## Protect your own files

1. **Datasets**: press *Choose folder* or *Choose files*. Nothing is copied, and BackupGuard only reads your originals. *Upload a copy* accepts drag and drop. It can be paused, and continued after a restart by choosing the same files again.
2. **Backups**: choose the dataset and *Local storage*, *AWS S3* or *Both*, then *Back up*. A later backup stores only new and changed files, as a new version.
3. **Verification Center**: press *Check*. L3 reads every stored byte and every original.
4. **Audit History** keeps each result. **Chunk Explorer** and **Manifest Explorer** show what was stored and signed. On **Datasets**, click a file for its preview, hashes, versions and history.

## Use AWS S3

1. Set up credentials with the AWS CLI (`aws configure`). Never type them into the app: it has no field for them and never shows them.
2. **Storage Connections**: enter your bucket and region, *Save*, then *Test connection*. The test only asks for settings and uploads nothing. `PERMISSION_DENIED` means that your AWS user may not ask, not that the setting is wrong.
3. Before each upload you see the amount of data and must confirm it.

*Emergency stop* cancels running S3 work and switches S3 off in this app. It changes nothing in AWS, and stored data is still billed. If S3 fails, the operation fails: the app never uses local storage instead without telling you.

BackupGuard never deletes S3 objects. Lab experiments leave objects under `backups/lab-…`; *List objects in S3* shows them, and you can delete them in the AWS console.

## Show that silent damage is found

**BackupGuard Lab**: generate files or choose a dataset, create a backup, inject damage, run the timestamp check, then run L3. *Inspect damage* shows the changed byte and bit. *Present* turns the page into eight guided steps for a projector.

For S3 there are two honest ways to make damage, because real objects are never overwritten:

| Way | What happens | L3 reports |
|---|---|---|
| Change what is read | The object stays intact; bytes are changed after the download. The page says "simulated". | `CORRUPTED` with the chunk |
| Upload a damaged variant | A damaged copy is uploaded under a new key. | `CONTENT_MISMATCH`, because its version ID is not the signed one |

**Edge Cases**, **Stress Testing** and **Benchmarks** run the real program and can be exported.

## Where things are kept

`%LOCALAPPDATA%\BackupGuard` holds the dataset list, local backups, audits, bucket name and `.env`. **Keep a copy of that `.env`**: it is the key that signs your backups, and without it they cannot be checked. It never belongs in Git.

Another place, port or limit can be set before the start with `LAB_WORKSPACE`, `LAB_PORT`, `LAB_MAX_FILE_MIB` and the others on the **Settings** page.

## Known limitations

- Only L3 exists. **L1, L2 and restore are not implemented.** BackupGuard reports damage and says what to do; it does not repair.
- L3 names the damaged chunk. The exact byte and bit come from a separate comparison with the original.
- L3 reads everything: checking S3 downloads the whole backup, and AWS may charge for that. The app shows amounts of data, never prices or your credit balance.
- Nothing runs on a schedule. A check runs when you start it.
- The Lab holds one experiment at a time, and it is deleted when the app stops. Datasets, backups and audits stay.
- Previews exist for images, text, CSV, audio, video and PDF that the browser can show. HTML is shown as text and never run.
- *Choose folder* opens a Windows dialog, sometimes behind the browser window.
- Sizes are limited by free disk space and the limits on the Settings page. A backup on the same disk needs as much space again.
- Damage reaches only experiments, so your lasting backups cannot be used to try it out.
- Mocked S3 in Benchmarks runs on this computer. Its times say nothing about AWS.
- The S3 permissions `s3:AbortMultipartUpload` and `s3:ListBucketMultipartUploads` are useful for large uploads: without them, parts of an interrupted upload may stay in the bucket.
