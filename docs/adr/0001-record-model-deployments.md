# Record every model deployment

Each scoring result refers to the deployment that produced it. A rollback creates
a new deployment of a previous model version so we can distinguish the periods
when that version was live. The latest deployment determines the active model,
with the higher deployment ID breaking ties.
