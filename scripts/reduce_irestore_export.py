"""Create a local HomeKit-only copy of an irestore v0.4.0 keychain export."""

import argparse
import base64
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile

HAP_GROUP = "com.apple.hap.pairing"
GROUP_VALUES = {"string": HAP_GROUP, "[]uint8": base64.b64encode(HAP_GROUP.encode("ascii")).decode("ascii")}
BTLE_LABEL = b"BTLE HomeKit Accessory Identifier"
CONTROLLER_LABELS = {
    b"HomeKit Pairing Identity",
    b"HomeKit Pairing Identity Backup",
    b"Backup of identity used to pair with HomeKit accessories",
}
ACCESSORY_LABEL = b"Paired HomeKit Accessory"
TEXT_CONTROLLER = re.compile(rb"[0-9a-fA-F]{64}\+[0-9a-fA-F]{64}")
TEXT_ACCESSORY = re.compile(rb"[0-9a-fA-F]{64}")
MAX_IMPORT_BYTES = 6 * 1024 * 1024  # Native irestore JSON limit in the Home Assistant form.


def unique_fields(pairs):
    """Prevent duplicate JSON fields from changing meaning when re-serialized."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def pairing_fields(record):
    """Return declared field types for a pairing record, including deletion markers."""
    group = record.get("agrp")
    if group not in GROUP_VALUES.values():
        return None
    order, types = record.get("_fieldOrder"), record.get("_fieldTypes")
    if not isinstance(order, str) or not isinstance(types, str):
        raise ValueError
    names, kinds = order.split(","), types.split(",")
    if (
        len(names) != len(kinds)
        or len(set(names)) != len(names)
        or any(not name or name.startswith("_") for name in names)
        or any(not kind for kind in kinds)
        or set(names) != {name for name in record if not name.startswith("_")}
    ):
        raise ValueError
    fields = dict(zip(names, kinds))
    group_kind = fields["agrp"]
    if group_kind == "[]uint8":
        group = base64.b64decode(group, validate=True).decode("ascii")
    elif group_kind != "string":
        raise ValueError
    if group != HAP_GROUP:
        return None
    if "tomb" in fields:
        tomb = record["tomb"]
        if fields["tomb"] != "int64" or type(tomb) is not int or tomb not in (0, 1):
            raise ValueError
    return fields


def declared_bytes(record, fields, name):
    try:
        return required_bytes(record, fields, name)
    except ValueError:
        return b""


def required_bytes(record, fields, name):
    value = record.get(name)
    if isinstance(value, str):
        if fields.get(name) == "string":
            return value.encode("utf-8")
        if fields.get(name) == "[]uint8":
            return base64.b64decode(value, validate=True)
    raise ValueError


@dataclass(repr=False)
class PairingRecords:
    selected: list = field(default_factory=list)
    controller_candidates: list = field(default_factory=list)
    deleted_identity: bool = False
    empty_record: bool = False
    has_accessory: bool = False


def read_pairings(source):
    """Keep live HAP records and note possible gaps without disclosing any record data."""
    with source.open("rb") as file:
        data = json.load(file, object_pairs_hook=unique_fields)
    records = data["General"]
    result = PairingRecords()
    if records is None:
        return result
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ValueError
    for record in records:
        if record.get("_fieldOrder") == record.get("_fieldTypes") == "" and all(
            name.startswith("_") for name in record
        ):
            result.empty_record = True
            continue
        fields = pairing_fields(record)
        if fields is None:
            continue
        labels = {declared_bytes(record, fields, name).partition(b":")[0] for name in ("svce", "labl", "desc")}
        if BTLE_LABEL in labels:
            continue
        if record.get("tomb") == 1:
            if labels & CONTROLLER_LABELS:
                result.deleted_identity = True
            continue
        result.selected.append(record)
        value = declared_bytes(record, fields, "v_Data")
        if len(value) == 32 or (ACCESSORY_LABEL in labels and TEXT_ACCESSORY.fullmatch(value)):
            result.has_accessory = True
        elif len(value) == 64 or TEXT_CONTROLLER.fullmatch(value):
            # A raw controller and a hexadecimal accessory pin can both occupy 64 bytes.
            # Home Assistant validates ambiguous candidates against the derived public key.
            result.controller_candidates.append(record)
    return result


def report_export_gaps(records):
    if records.deleted_identity:
        print("Found a deleted controller identity label. Deleted records cannot be used.", file=sys.stderr)
    if records.empty_record:
        print("Found an empty record. irestore may have failed to decode an item of unknown type.", file=sys.stderr)


def report_missing_identity(records):
    report_export_gaps(records)
    print(
        "The export contains no HomeKit controller identity in a recognised format (irestore_no_controller). "
        "Paired HomeKit Accessory values with 64 hexadecimal characters are accessory public keys. "
        "Setup also needs an administrator's controller key pair. "
        "If you selected records manually, run this tool on the original irestore export. "
        "Try an encrypted backup from an administrator of the same Apple Home. "
        "To keep the original accessory keys, use --controller-from with the second irestore JSON file.",
        file=sys.stderr,
    )


class ValidationError(Exception):
    """Only fixed guidance may be displayed to the user."""


def validate_pairings(records):
    """Check a reduced export for new sensor setup without contacting any devices."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    except ImportError:
        raise ValidationError(
            "Local validation needs the cryptography package. Install it in the Python environment running this tool."
        ) from None

    controllers = {}
    accessories = {}
    candidate_count = accessory_count = 0
    ambiguous_mismatch = False
    for record in records:
        fields = pairing_fields(record)
        labels = {declared_bytes(record, fields, name).partition(b":")[0] for name in ("svce", "labl", "desc")}
        accessory_label = ACCESSORY_LABEL in labels
        controller_label = bool(labels & CONTROLLER_LABELS)
        account = required_bytes(record, fields, "acct")
        value = required_bytes(record, fields, "v_Data")
        text_pair = TEXT_CONTROLLER.fullmatch(value)
        if text_pair:
            value = bytes.fromhex(value.replace(b"+", b"").decode("ascii"))
        elif accessory_label and TEXT_ACCESSORY.fullmatch(value):
            value = bytes.fromhex(value.decode("ascii"))
        if len(value) == 64:
            candidate_count += 1
            if candidate_count > 64:
                raise ValidationError("More than 64 controller candidates. Select fewer pairing records.")
            public = Ed25519PrivateKey.from_private_bytes(value[32:]).public_key()
            if public.public_bytes(Encoding.Raw, PublicFormat.Raw) != value[:32]:
                if text_pair or (controller_label and not accessory_label):
                    raise ValidationError(KEY_MISMATCH)
                # Some accessories and metadata also occupy 64 bytes. Match the HA importer.
                ambiguous_mismatch |= not accessory_label
                continue
            identifier = checked_identifier(account)
            if controllers.setdefault(identifier, value) != value:
                raise ValidationError(CONFLICT)
        elif len(value) == 32:
            accessory_count += 1
            if accessory_count > 64:
                raise ValidationError("More than 64 accessory records. Select fewer pairing records.")
            identifier = checked_identifier(account)
            pin = (identifier, value)
            if accessories.setdefault(identifier.lower(), pin) != pin:
                raise ValidationError(CONFLICT)
        elif controller_label and not accessory_label:
            raise ValidationError("Unsupported controller key format (irestore_unsupported_key_format). Export again.")
    if not controllers:
        if ambiguous_mismatch:
            raise ValidationError(KEY_MISMATCH)
        raise ValidationError(
            "No usable controller (irestore_no_controller). Try another administrator backup from the same Apple Home."
        )
    if not accessories:
        raise ValidationError(
            "No accessory keys for new devices. Include the paired accessory records for your HomePods."
        )
    return len(controllers), len(accessories)


KEY_MISMATCH = "Controller keys do not match (irestore_controller_key_mismatch). Try a fresh encrypted backup."
CONFLICT = "Conflicting pairing records (irestore_conflicting_records). Try a fresh export from one backup."


def checked_identifier(account):
    identifier = account.decode("utf-8")
    if not identifier or len(identifier) > 256 or any(ord(char) < 32 for char in identifier):
        raise ValueError
    return identifier


def main():
    parser = argparse.ArgumentParser(
        description="Make a smaller irestore export in the same private local folder as the original. "
        "Paste the new JSON file into HomePod Sensor Link."
    )
    parser.add_argument("source", type=Path, help="path to the keychain.json file exported by irestore v0.4.0")
    parser.add_argument(
        "--controller-from",
        type=Path,
        help="use controller candidates from a second authorised irestore export of the same Apple Home "
        "only when the source has none. Home Assistant verifies the keys and permissions.",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="check key pairs and accessory records for new devices before writing (requires cryptography)",
    )
    args = parser.parse_args()
    source = args.source
    try:
        primary = read_pairings(source)
        if not primary.selected:
            report_export_gaps(primary)
            print("No HomeKit pairing records were found in the irestore export.", file=sys.stderr)
            return 1
        if args.controller_from and primary.controller_candidates:
            print(
                "The original export already has possible controller records. Try it without --controller-from. "
                "If Home Assistant reports irestore_no_controller, use a separate copy with only confirmed "
                "accessory records as the first file. Keep the original unchanged.",
                file=sys.stderr,
            )
            return 1
        selected = primary.selected
        if args.controller_from:
            if not primary.has_accessory:
                report_export_gaps(primary)
                print("No accessory keys were found in the original export.", file=sys.stderr)
                return 1
            supplement = read_pairings(args.controller_from)
            if not supplement.controller_candidates:
                report_export_gaps(supplement)
                print(
                    "No controller identity found in the second export (irestore_no_controller). "
                    "Choose another administrator export from the same Apple Home.",
                    file=sys.stderr,
                )
                return 1
            selected = [*primary.selected, *supplement.controller_candidates]
        elif not primary.controller_candidates and not args.validate:
            report_missing_identity(primary)
            return 1
        content = json.dumps({"General": selected}, separators=(",", ":")).encode("utf-8")
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        print(
            "The tool could not read the irestore export. Check the file path or export the backup again.",
            file=sys.stderr,
        )
        return 1

    if len(content) > MAX_IMPORT_BYTES:
        print("The HomeKit records still exceed 6 MiB. Select the records for the intended HomePods.", file=sys.stderr)
        return 1

    if args.validate:
        try:
            controllers, accessories = validate_pairings(selected)
        except ValidationError as error:
            report_export_gaps(primary)
            print(error, file=sys.stderr)
            return 1
        except (ValueError, KeyError, TypeError):
            print(
                "Invalid pairing data (irestore_invalid_records). Export the original backup again.",
                file=sys.stderr,
            )
            return 1
        print(f"Verified controller key pairs: {controllers}. Unique accessory records: {accessories}.")
        print("Home Assistant still needs to check device matches, connectivity and administrator permissions.")

    try:
        output = NamedTemporaryFile(dir=source.parent, prefix="homepod-irestore-", suffix=".json", delete=False)
        try:
            with output:
                output.write(content)
        except OSError:
            Path(output.name).unlink(missing_ok=True)
            raise
    except OSError:
        print("The tool could not save the reduced export. Check write access to the private folder.", file=sys.stderr)
        return 1

    print(f"Paste the contents of {output.name} into HomePod Sensor Link.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
