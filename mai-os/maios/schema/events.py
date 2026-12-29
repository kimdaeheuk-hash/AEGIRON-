"""Event type names. Payloads are the JSON dump of the named model."""

ASSET_REGISTERED = "ASSET_REGISTERED"  # payload: Asset
OBSERVATION_RECEIVED = "OBSERVATION_RECEIVED"  # payload: Observation
ESTIMATE_UPDATED = "ESTIMATE_UPDATED"  # payload: StateEstimate
FRESHNESS_CHANGED = "FRESHNESS_CHANGED"  # payload: {asset_id, old, new}
LOST_SUSPECTED = "LOST_SUSPECTED"  # payload: {asset_id, silent_s}
TASK_UPSERTED = "TASK_UPSERTED"  # payload: Task
PROPOSAL_CREATED = "PROPOSAL_CREATED"  # payload: Proposal
PROPOSAL_DECIDED = "PROPOSAL_DECIDED"  # payload: Approval
COMMAND_UPDATED = "COMMAND_UPDATED"  # payload: Command
PROPOSAL_UPDATED = "PROPOSAL_UPDATED"  # payload: Proposal (status change, e.g. EXPIRED)
VEHICLE_PROBLEM = "VEHICLE_PROBLEM"  # payload: {asset_id, reason}, e.g. it refused to arm
INPUT_REJECTED = "INPUT_REJECTED"  # payload: {asset_id, kind, reason, obs_id}
