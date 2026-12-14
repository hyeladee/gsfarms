from typing import TypedDict

# One changed field in the audit entry of an update (§1.3.3). "from" is a
# Python keyword, so the class syntax cannot be used.
FieldChange = TypedDict("FieldChange", {"from": object, "to": object})
