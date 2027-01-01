"""User mapping (design: Phase 3; Req 5).

* :mod:`ocm.mapping.formats`: pure identity, email-matching and CSV functions.
* :mod:`ocm.mapping.directory`: ``DirectoryImporter`` (Req 5.1).
* :mod:`ocm.mapping.users`: ``UserMapper`` for CSV, manual and email mappings (Req 5.2, 5.5).
* :mod:`ocm.mapping.validator`: ``MappingValidator`` for destination accounts (Req 5.3).
* :mod:`ocm.mapping.gate`: the pure mapping gate used by run and dispatch (Req 5.4).
* :mod:`ocm.mapping.permissions`: `PermissionTranslator` and `RoleTable` (Req 6).
"""

from ocm.mapping.directory import DirectoryImporter, DirectoryImportResult, DirectorySource
from ocm.mapping.formats import (
    CSV_COLUMNS,
    CsvIssue,
    CsvParseResult,
    EmailMatch,
    MappingRow,
    identity_error,
    identity_key,
    match_by_email,
    parse_mappings_csv,
    serialize_mappings_csv,
)
from ocm.mapping.gate import (
    MAPPING_OPTIONS,
    GateDecision,
    MappingState,
    evaluate_gate,
    job_gate,
    job_mapping_states,
    mappings_required,
    referenced_owners,
)
from ocm.mapping.permissions import (
    PermissionOptions,
    PermissionTranslator,
    PlannedPermission,
    PrincipalMap,
    RoleTable,
)
from ocm.mapping.users import AutoMatchResult, CsvImportResult, InvalidIdentityError, UserMapper
from ocm.mapping.validator import (
    DEST_INACTIVE,
    DEST_NOT_FOUND,
    DEST_NOT_USER,
    DestinationEntry,
    MappingValidator,
    ValidationResult,
    check_destination,
)

__all__ = [
    "CSV_COLUMNS",
    "DEST_INACTIVE",
    "DEST_NOT_FOUND",
    "DEST_NOT_USER",
    "MAPPING_OPTIONS",
    "AutoMatchResult",
    "CsvImportResult",
    "CsvIssue",
    "CsvParseResult",
    "DestinationEntry",
    "DirectoryImportResult",
    "DirectoryImporter",
    "DirectorySource",
    "EmailMatch",
    "GateDecision",
    "InvalidIdentityError",
    "MappingRow",
    "MappingState",
    "MappingValidator",
    "PermissionOptions",
    "PermissionTranslator",
    "PlannedPermission",
    "PrincipalMap",
    "RoleTable",
    "UserMapper",
    "ValidationResult",
    "check_destination",
    "evaluate_gate",
    "identity_error",
    "identity_key",
    "job_gate",
    "job_mapping_states",
    "mappings_required",
    "match_by_email",
    "parse_mappings_csv",
    "referenced_owners",
    "serialize_mappings_csv",
]
