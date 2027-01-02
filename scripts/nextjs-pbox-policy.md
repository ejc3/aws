## Shared Next.js host: run heavy work on pbox

**RAM comes first. Run memory-heavy or CPU-heavy work on your own pbox, not on this shared host.**
CPU work can queue. Running out of physical RAM stalls or kills other people's dev servers and
agent sessions. Swap and throttling are not substitutes for RAM.

- Estimate the aggregate peak RAM of all simultaneous workers and child processes, including
  compilers, test workers and browsers. Add headroom for the OS and run-to-run variation. Use a
  prior CI/pbox measurement; if you don't know the peak, measure it on pbox. Pick the smallest
  flavor that fits the RAM budget, then size CPU and disk. Use a memory flavor for RAM-heavy work.
- Keep edits, small targeted checks, and the existing dev servers here. Run heavy builds,
  browser suites, large tests and parallel jobs on pbox or in the project's existing CI.
- Check `pbox status` and `pbox flavors`. The owner chooses an assigned/free slot N, for example
  `pbox up N memory-32`. Save the printed instance ID, then use `pbox ssh N --instance ID`
  and `pbox down N --instance ID`. Members have one box: use
  `pbox up memory-32`, `pbox ssh` and `pbox down`. Use pbox's direct SSH path from this dev
  account, never a jumpbox. Copy results back and stop your box when done. If you cannot get
  a pbox, report the blocker; don't run the heavy job here instead.
- A pbox's `/mnt/work` is cleaned hourly: caches unused for 2 days and task directories unused for 7
  go, sooner when it is over 85% full. Put a `.pbox-keep` file in any directory you need for longer.

## Personal S3 bucket for large files, media, and archives

Every account on `nextjs-dev` has its own private S3 bucket in `us-west-1` (same region: `$0`
transfer, isolated by bucket policy so only your own container and administration can access it):

```bash
USER_BUCKET="s3://ejc3-user-storage-$(whoami)-$(aws sts get-caller-identity --query Account --output text)"
```

Keep active git repos, code, and worktrees on local EBS. Offload large media, video/image renders,
screenshots, Playwright dumps, datasets, and old archives to `$USER_BUCKET`, verify the upload
(`aws s3 ls`), and delete the local copy so the shared 2.9 TB EBS does not fill up.

Lifecycle rules on `$USER_BUCKET`:
- **`scratch/`**: auto-deleted after **14 days** (stays in S3 Standard — use for temporary renders,
  frame sequences, captures, and benchmark outputs).
- **All other prefixes** (e.g. `videos/`, `renders/`, `archives/`): S3 Standard -> **Standard-IA**
  at **30 days** (`$14.40/TB-mo`, ~6.7× cheaper than EBS) -> **Glacier Instant Retrieval** at **90
  days** (`$5/TB-mo`, ~19× cheaper than EBS, instant reads) for files > 128 KiB. Pass
  `--storage-class GLACIER_IR` at upload for immediate `$5/TB-mo` archiving of finished files kept
  90+ days (or `--storage-class ONEZONE_IA` for `$11.50/TB-mo`, 30-day min, single-AZ).
- **Incomplete multipart uploads**: aborted automatically after **7 days**.
