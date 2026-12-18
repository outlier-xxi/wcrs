# Keep the financial snapshot and select the model per attempt

Commit each Scoring submission before prediction so a retry after a crash can recover the same Company details. Each new attempt uses the Active model, allowing a repaired deployment to recover a transient failure while preserving the deployment used by each recorded attempt. Once a live prediction succeeds, retries return it unchanged and a fresh assessment requires a new submission.
