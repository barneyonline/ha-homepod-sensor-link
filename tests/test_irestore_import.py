"""Native irestore v0.4.0 imports using generated, disposable credentials only."""

import asyncio
import base64
from copy import deepcopy
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from homeassistant.components.http.server import MAX_CLIENT_SIZE
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig

from custom_components.homepod_sensor_link import config_flow, importer, provisioning, vault as vault_module
from custom_components.homepod_sensor_link.diagnostics import async_get_config_entry_diagnostics
from custom_components.homepod_sensor_link.engine import SafetyFailure
from custom_components.homepod_sensor_link.importer import MAX_IMPORT, MAX_RAW_IMPORT, parse_export
import test_flow_lifecycle as flow_fixtures
import test_onboarding_v2 as fixtures


def b64(value):
    return base64.b64encode(value).decode("ascii")


def record(identifier, value, *, byte_account=False, byte_group=False, group="com.apple.hap.pairing", tomb=0):
    # Go reflect.TypeOf([]byte{}).String() is []uint8, not []byte.
    return {
        "_fieldOrder": "v_Data,tomb,acct,agrp",
        "_fieldTypes": f"[]uint8,int64,{'[]uint8' if byte_account else 'string'},{'[]uint8' if byte_group else 'string'}",
        "v_Data": b64(value),
        "tomb": tomb,
        "acct": b64(identifier.encode()) if byte_account else identifier,
        "agrp": b64(group.encode()) if byte_group else group,
        "_class": 6,
        "_version": 3,
        "_wkey": "discarded-bookkeeping",
    }


def dump(source=None, accessory=None, **encoding):
    if source is None:
        seed = bytes(range(32))
        public = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw()
        source = {"iOSPairingId": " Disposable-é-Owner ", "iOSDeviceLTPK": public.hex(), "iOSDeviceLTSK": seed.hex()}
    accessory = accessory or {
        "accessory_id": ":".join(f"{n:02X}" for n in range(170, 176)),
        "accessory_key": bytes(range(224, 256)).hex(),
    }
    return {
        "General": [
            record(
                source["iOSPairingId"], bytes.fromhex(source["iOSDeviceLTPK"] + source["iOSDeviceLTSK"]), **encoding
            ),
            record(accessory["accessory_id"], bytes.fromhex(accessory["accessory_key"]), **encoding),
        ],
        "Internet": None,
        "Certs": [],
        "Keys": [],
    }


def labeled_record(identifier, value, label, *, field="svce", byte_label=True):
    row = record(identifier, value)
    row["_fieldOrder"] += f",{field}"
    row["_fieldTypes"] += ",[]uint8" if byte_label else ",string"
    row[field] = b64(label.encode()) if byte_label else label
    return row


def text_dump(source, accessory, *, byte_label=True):
    controller = f"{source['iOSDeviceLTPK']}+{source['iOSDeviceLTSK']}".encode()
    return {
        "General": [
            labeled_record(
                source["iOSPairingId"], controller, "HomeKit Pairing Identity Backup", byte_label=byte_label
            ),
            labeled_record(
                accessory["accessory_id"],
                accessory["accessory_key"].upper().encode(),
                "Paired HomeKit Accessory: disposable",
                field="labl",
                byte_label=byte_label,
            ),
            labeled_record(
                "bluetooth-metadata",
                bytes(16),
                "BTLE HomeKit Accessory Identifier: disposable",
                byte_label=byte_label,
            ),
        ],
    }


class IrestoreParserTests(unittest.TestCase):
    def reject(self, value, reason="irestore_invalid_records"):
        content = json.dumps(value) if not isinstance(value, (str, bytes)) else value
        try:
            parse_export(content)
        except SafetyFailure as error:
            self.assertEqual(str(error), reason)
            self.assertIsNone(error.__context__)
            self.assertIsNone(error.__cause__)
            # No inner JSONDecodeError.doc or decoder frame containing the dump.
            self.assertIsNone(error.__traceback__.tb_next.tb_next)
            self.assertEqual(error.__traceback__.tb_next.tb_frame.f_locals["content"], b"")
        else:
            self.fail("Invalid export was accepted")

    def test_both_attribute_encodings_preserve_every_key_byte_and_exact_accounts(self):
        for byte_account in (False, True):
            for byte_group in (False, True):
                data = dump(byte_account=byte_account, byte_group=byte_group)
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                result = parse_export(b"\xef\xbb\xbf" + raw)
                controller = result["controllers"][0]
                self.assertEqual(controller["iOSPairingId"], " Disposable-é-Owner ")
                self.assertEqual(bytes.fromhex(controller["iOSDeviceLTSK"]), bytes(range(32)))
                self.assertEqual(
                    bytes.fromhex(controller["iOSDeviceLTPK"] + controller["iOSDeviceLTSK"]),
                    base64.b64decode(data["General"][0]["v_Data"]),
                )
                self.assertEqual(
                    result["accessories"], {":".join(f"{n:02x}" for n in range(170, 176)): bytes(range(224, 256)).hex()}
                )
                self.assertEqual(
                    result["accessory_identifiers"],
                    {":".join(f"{n:02x}" for n in range(170, 176)): ":".join(f"{n:02X}" for n in range(170, 176))},
                )
                self.assertEqual(set(result), {"controllers", "accessories", "accessory_identifiers"})

    def test_declared_strings_are_never_guessed_as_base64_or_hex(self):
        data = dump()
        data["General"][0]["acct"] = "YWJj"
        data["General"][1]["_fieldTypes"] = "string,int64,string,string"
        data["General"][1]["v_Data"] = "a" * 32
        result = parse_export(json.dumps(data))
        self.assertEqual(result["controllers"][0]["iOSPairingId"], "YWJj")
        self.assertEqual(next(iter(result["accessories"].values())), b"a".hex() * 32)
        data["General"][1]["v_Data"] = "ab" * 32
        # This unlabeled 64-byte string cannot prove a controller or identify an accessory pin.
        self.assertEqual(parse_export(json.dumps(data))["accessories"], {})

    def test_unrelated_categories_groups_and_deleted_records_are_discarded(self):
        data = dump()
        expected = parse_export(json.dumps(data))
        for byte_group in (False, True):
            unrelated = record(
                "unrelated-password-account", b"unrelated-password", group="other.group", byte_group=byte_group
            )
            unrelated["v_Data"] = "not even base64"
            unrelated["acct"] = {"unrelated": "secret"}
            data["General"].append(unrelated)
        deleted = record("deleted-account", b"deleted-secret", tomb=1)
        deleted["v_Data"] = "malformed deleted key"
        data["General"].append(deleted)
        deleted_conflict = deepcopy(data["General"][0])
        deleted_conflict.update(tomb=1, v_Data=b64(bytes(64)))
        data["General"].append(deleted_conflict)
        no_group = {"acct": "unrelated-account", "_fieldOrder": "acct", "_fieldTypes": "string"}
        data["General"].append(no_group)
        for category in ("Internet", "Keys", "Certs", "unrelated-category"):
            data[category] = [{"unrelated": "unrelated-password"}, *deepcopy(dump()["General"])]
        result = parse_export(json.dumps(data))
        self.assertEqual(result, expected)
        self.assertNotIn("unrelated", json.dumps(result))
        self.assertNotIn("deleted", json.dumps(result))

    def test_live_records_without_optional_tombstone_attribute_are_imported(self):
        data = dump()
        expected = parse_export(json.dumps(data))
        for row in data["General"]:
            del row["tomb"]
            row["_fieldOrder"] = "agrp,acct,v_Data"
            row["_fieldTypes"] = "string,string,[]uint8"
        self.assertEqual(parse_export(json.dumps(data)), expected)

    def test_irestore_empty_parse_record_does_not_block_complete_pairings(self):
        data = dump()
        expected = parse_export(json.dumps(data))
        partial = {"_fieldOrder": "", "_fieldTypes": "", "_class": 6, "_version": 3}
        data["General"].insert(0, partial)
        self.assertEqual(parse_export(json.dumps(data)), expected)
        partial["acct"] = "inconsistent-account"
        self.reject(data)

    def test_unsupported_unclassified_record_does_not_block_valid_pairings(self):
        source, accessory, _ = fixtures.export_fixture()
        data = text_dump(source, accessory)
        expected = parse_export(json.dumps(data))
        for width in (36, 64):
            data["General"].append(labeled_record("other-record", b"x" * width, "Unknown record"))
        for width in (0, 1, 31, 33, 63, 65, 96):
            paired = labeled_record("unusable-accessory", bytes(width), "Paired HomeKit Accessory")
            paired["_fieldOrder"] += ",desc"
            paired["_fieldTypes"] += ",string"
            paired["desc"] = "HomeKit Pairing Identity"
            data["General"].append(paired)
        self.assertEqual(parse_export(json.dumps(data)), expected)

    def test_unsupported_payload_still_requires_a_valid_account(self):
        for label in ("Paired HomeKit Accessory", "Unknown record"):
            data = dump()
            expected = parse_export(json.dumps(data))
            pairing = labeled_record("unusable-accessory", bytes(36), label)
            pairing["_fieldTypes"] = pairing["_fieldTypes"].replace("int64,string", "int64,[]uint8", 1)
            data["General"].append(pairing)
            pairing["acct"] = b64(b"\xff")
            self.assertEqual(parse_export(json.dumps(data)), expected)
            pairing["v_Data"] = b64(bytes(64))
            self.assertEqual(parse_export(json.dumps(data)), expected)
            pairing["v_Data"] = b64(bytes(32))
            self.reject(data)
            pairing["v_Data"] = b64(bytes(36))
            pairing["acct"] = "!invalid!"
            self.reject(data)
            del pairing["acct"]
            pairing["_fieldOrder"] = pairing["_fieldOrder"].replace(",acct", "", 1)
            pairing["_fieldTypes"] = pairing["_fieldTypes"].replace("int64,[]uint8", "int64", 1)
            self.reject(data)

    def test_bluetooth_identifier_metadata_is_not_treated_as_a_pairing_key(self):
        data = dump()
        expected = parse_export(json.dumps(data))
        for field, kind in (("svce", "string"), ("labl", "[]uint8"), ("desc", "string")):
            for length in (16, 32, 64):
                row = record("bluetooth-identifier", bytes(length))
                label = "BTLE HomeKit Accessory Identifier"
                row.update(_fieldOrder=f"{row['_fieldOrder']},{field}", _fieldTypes=f"{row['_fieldTypes']},{kind}")
                row[field] = label if kind == "string" else b64(label.encode())
                data["General"].append(row)
        self.assertEqual(parse_export(json.dumps(data)), expected)

    def test_native_text_keys_and_suffixed_bluetooth_metadata(self):
        source, accessory, _ = fixtures.export_fixture()
        expected = parse_export(json.dumps(dump(source, accessory)))
        for byte_label in (True, False):
            data = text_dump(source, accessory, byte_label=byte_label)
            self.assertEqual(parse_export(json.dumps(data)), expected)
            bluetooth = data["General"][2]
            bluetooth["v_Data"] = b64(bytes(32))
            self.assertEqual(parse_export(json.dumps(data)), expected)
            # The keys can also be stored as raw bytes with these labels.
            for row, raw in zip(data["General"][:2], dump(source, accessory)["General"], strict=True):
                row["v_Data"] = raw["v_Data"]
            self.assertEqual(parse_export(json.dumps(data)), expected)
        raw_identity = bytes.fromhex(source["iOSDeviceLTPK"] + source["iOSDeviceLTSK"])
        data = dump(source, accessory)
        row = labeled_record(source["iOSPairingId"], raw_identity, "unused metadata", field="desc")
        row["desc"] = "!invalid!"
        data["General"][0] = row
        self.assertEqual(parse_export(json.dumps(data)), expected)

    def test_mislabeled_raw_controller_proofs_are_unique_and_follow_record_limit(self):
        source, _, _ = fixtures.export_fixture()
        raw = bytes.fromhex(source["iOSDeviceLTPK"] + source["iOSDeviceLTSK"])
        controller = labeled_record(source["iOSPairingId"], raw, "Paired HomeKit Accessory: disposable")
        with patch.object(importer, "_public", wraps=importer._public) as derive_public:
            self.assertEqual(parse_export(json.dumps({"General": [controller]}))["controllers"], [source])
            derive_public.assert_called_once()
            derive_public.reset_mock()
            self.reject({"General": [controller] * 1000})
            derive_public.assert_not_called()

    def test_labeled_text_keys_still_reject_bad_controller_keys_and_conflicting_pins(self):
        source, accessory, _ = fixtures.export_fixture()
        for index, value, reason in (
            (0, f"{source['iOSDeviceLTSK']}+{source['iOSDeviceLTPK']}".encode(), "irestore_controller_key_mismatch"),
            (0, b"g" * 64 + b"+" + b"0" * 64, "irestore_unsupported_key_format"),
        ):
            data = text_dump(source, accessory)
            data["General"][index]["v_Data"] = b64(value)
            self.reject(data, reason)
        data = text_dump(source, accessory)
        data["General"].append(labeled_record("bad-identity", bytes(64), "HomeKit Pairing Identity"))
        self.reject(data, "irestore_controller_key_mismatch")
        for value in (b"g" * 64, b"0" * 63 + b" "):
            data = text_dump(source, accessory)
            data["General"][1]["v_Data"] = b64(value)
            self.assertEqual(parse_export(json.dumps(data))["accessories"], {})
            del data["General"][0]
            self.reject(data, "irestore_no_controller")
        data = text_dump(source, accessory)
        conflicting = deepcopy(data["General"][1])
        conflicting["v_Data"] = b64((bytes(32).hex()).encode())
        data["General"].append(conflicting)
        self.reject(data, "irestore_conflicting_records")

    def test_malformed_metadata_and_wrong_field_types_fail_closed(self):
        modifications = [
            {"_fieldOrder": None},
            {"_fieldTypes": []},
            {"_fieldTypes": "[]uint8,int64,string"},
            {"_fieldOrder": "v_Data,tomb,acct,acct"},
            {"_fieldOrder": "v_Data,tomb,acct,"},
            {"_fieldOrder": "v_Data,tomb,acct,_agrp"},
            {"_fieldTypes": "[]uint8,int64,string,"},
            {"_fieldOrder": "v_Data,tomb,acct,missing"},
            {"_fieldTypes": "[]byte,int64,string,string"},
            {"_fieldTypes": "[]uint8,int64,int64,string"},
            {"_fieldTypes": "[]uint8,int64,string,time.Time"},
            {"_fieldTypes": "[]uint8,string,string,string"},
            {"_fieldTypes": "[]uint8,bool,string,string", "tomb": False},
            {"acct": 123},
            {"tomb": True},
            {"tomb": "1"},
            {"tomb": 2},
            {"tomb": -1},
            {"unexpected_attribute": "secret"},
        ]
        for update in modifications:
            with self.subTest(update=update):
                data = dump()
                data["General"][0].update(update)
                self.reject(data)
        for value in ({}, "invalid", [None], [False]):
            self.reject({"General": value})
        for field in ("_fieldOrder", "_fieldTypes", "acct", "agrp", "v_Data"):
            data = dump()
            del data["General"][1][field]
            self.reject(data)

    def test_malformed_base64_utf8_identifiers_and_key_pairs_fail_closed(self):
        for field in ("acct", "agrp", "v_Data"):
            for value in (None, "!invalid!", "YQ", "YQ==\n", "é"):
                data = dump(byte_account=True, byte_group=True)
                data["General"][0][field] = value
                self.reject(data)
        for value in (b"\xff", b"", b"account\x00", b"x" * 257):
            data = dump(byte_account=True)
            data["General"][0]["acct"] = b64(value)
            self.reject(data)
        data = dump()
        data["General"][0]["v_Data"] = b64(bytes(64))
        self.reject(data, "irestore_controller_key_mismatch")
        data = dump()
        data["General"][0]["v_Data"] = b64(base64.b64decode(data["General"][0]["v_Data"])[::-1])
        self.reject(data, "irestore_controller_key_mismatch")
        self.reject('{"General": [], "General": []}', "invalid_credential_export")
        self.reject('{"General": ["unrelated-private-secret"', "invalid_credential_export")
        self.reject('{"General":' + "[" * 2000, "invalid_credential_export")

    def test_identical_duplicates_deduplicate_but_conflicting_pins_and_identities_fail(self):
        data = dump()
        expected = parse_export(json.dumps(data))
        data["General"] *= 2
        self.assertEqual(parse_export(json.dumps(data)), expected)
        original = dump()
        data = deepcopy(original)
        different_source, _, _ = fixtures.export_fixture()
        data["General"].append(dump(different_source)["General"][0])
        data["General"][-1]["acct"] = original["General"][0]["acct"]
        self.reject(data, "irestore_conflicting_records")
        for update in ({"v_Data": b64(b"a" * 32)}, {"acct": original["General"][1]["acct"].lower()}):
            data = deepcopy(original)
            extra = deepcopy(data["General"][1])
            extra.update(update)
            data["General"].append(extra)
            self.reject(data, "irestore_conflicting_records")

    def test_raw_utf8_boundaries_and_existing_normalized_limits(self):
        data = dump()
        data["Internet"] = "private-unrelated-secret-" * 10000
        text = json.dumps(data)
        self.assertGreater(len(text), MAX_IMPORT)
        expected = parse_export(text)
        boundary = text + " " * (MAX_RAW_IMPORT - len(text))
        self.assertEqual(parse_export(boundary), expected)
        self.assertEqual(parse_export(boundary.encode()), expected)
        self.reject(boundary + " ", "credential_export_too_large")
        self.reject((boundary + " ").encode(), "credential_export_too_large")
        unicode_dump = dump()
        unicode_dump["Keys"] = "é" * (MAX_RAW_IMPORT // 2)
        unicode_text = json.dumps(unicode_dump, ensure_ascii=False)
        self.assertLess(len(unicode_text), MAX_RAW_IMPORT)
        self.assertGreater(len(unicode_text.encode()), MAX_RAW_IMPORT)
        self.reject(unicode_text, "credential_export_too_large")
        # Normalized and selected CSV imports keep their original byte cap.
        _, _, normalized = fixtures.export_fixture()
        value = json.dumps(normalized)
        self.assertTrue(parse_export(value + " " * (MAX_IMPORT - len(value))))
        self.reject(value + " " * (MAX_IMPORT + 1 - len(value)), "credential_export_too_large")
        self.reject("Account,Password,App / Group\n" + " " * MAX_IMPORT, "credential_export_too_large")
        self.reject({"General": []}, "irestore_no_controller")
        self.reject({"General": None}, "irestore_no_controller")
        self.reject({"General": dump()["General"][1:]}, "irestore_no_controller")
        for index in (0, 1):
            data = dump()
            data["General"] = [data["General"][0]] * (64 if index == 0 else 1) + [data["General"][1]] * (
                64 if index == 1 else 1
            )
            self.assertTrue(parse_export(json.dumps(data)))
            data["General"].append(data["General"][index])
            self.reject(data)

    def test_actual_ha_text_and_request_limits_leave_room_for_json_escaping(self):
        selector = TextSelector(TextSelectorConfig(multiline=True, autocomplete="off"))
        document = '{"General":[]}'
        raw = document + "\n" * (MAX_RAW_IMPORT - len(document))
        self.assertEqual(selector(raw), raw)
        request = json.dumps({"credential_export": raw}, ensure_ascii=False).encode("utf-8")
        self.assertLess(len(request), MAX_CLIENT_SIZE)
        self.assertEqual(MAX_CLIENT_SIZE, 16 * 1024 * 1024)

    def test_all_existing_json_and_csv_formats_normalize_to_the_same_credentials(self):
        source, accessory, typed = fixtures.export_fixture()
        expected = parse_export(json.dumps(dump(source, accessory)))
        flat = {
            **source,
            "AccessoryPairingID": accessory["accessory_id"],
            "AccessoryLTPK": accessory["accessory_key"],
        }
        csv = (
            "Account,Password,App / Group\n"
            f"{source['iOSPairingId']},{source['iOSDeviceLTPK']}{source['iOSDeviceLTSK']},com.apple.hap.pairing\n"
            f"{accessory['accessory_id']},{accessory['accessory_key']},com.apple.hap.pairing\n"
        )
        for content in (
            json.dumps(typed),
            json.dumps(flat),
            json.dumps({accessory["accessory_id"]: flat}),
            json.dumps({"General": dump(source, accessory)["General"]}),
            csv,
        ):
            self.assertEqual(parse_export(content), expected)

    def test_csv_keeps_valid_keys_when_explorer_also_exports_bluetooth_metadata(self):
        source, accessory, _ = fixtures.export_fixture()
        controller_key = source["iOSDeviceLTPK"] + source["iOSDeviceLTSK"]
        group = "com.apple.hap.pairing"
        expected = parse_export(json.dumps(dump(source, accessory)))
        for label_column in ("Service", "Label"):
            csv = (
                f"Account,Password,App / Group,{label_column}\n"
                f"{source['iOSPairingId']},{controller_key},{group},HomeKit Pairing Identity Backup\n"
                f"identifier,16 bytes (binary),{group},BTLE HomeKit Accessory Identifier\n"
                f"{accessory['accessory_id']},{accessory['accessory_key']},{group},Paired HomeKit Accessory\n"
            )
            self.assertEqual(parse_export(csv), expected)


def write_export(path, rows):
    path.write_text(json.dumps({"General": rows}), encoding="utf-8")


def run_reducer(source, controller_rows=None, *, validate=False):
    script = Path(__file__).resolve().parents[1] / "scripts/reduce_irestore_export.py"
    command = [sys.executable, script, source]
    if validate:
        command.append("--validate")
    if controller_rows is not None:
        second = source.parent / "admin.json"
        write_export(second, controller_rows)
        command.extend(["--controller-from", second])
    return subprocess.run(command, capture_output=True, text=True, check=False)


def combine_exports(rows, controller_rows):
    """Run the standalone reducer and return the only output from a successful merge."""
    with TemporaryDirectory() as directory:
        source = Path(directory) / "keychain.json"
        write_export(source, rows)
        result = run_reducer(source, controller_rows)
        if result.returncode:
            raise AssertionError(result.stderr)
        (output,) = source.parent.glob("homepod-irestore-*.json")
        return output.read_text(encoding="utf-8")


class IrestoreReductionTests(unittest.TestCase):
    def test_local_validation_matches_import_and_counts_unique_records(self):
        identity, accessory, _ = fixtures.export_fixture()
        controller, paired, bluetooth = text_dump(identity, accessory)["General"]
        raw = dump(identity, accessory, byte_account=True, byte_group=True)["General"]
        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            for rows, extra in (
                ([controller, paired, bluetooth, *raw], None),
                ([paired], [controller]),
                (
                    [
                        *raw,
                        labeled_record("metadata", bytes(64), "Paired HomeKit Accessory"),
                    ],
                    None,
                ),
            ):
                write_export(source, rows)
                result = run_reducer(source, extra, validate=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "Verified controller key pairs: 1. Unique accessory records: 1",
                    result.stdout,
                )
                self.assertIn("administrator permissions", result.stdout)
                self.assertNotIn(controller["acct"], result.stdout + result.stderr)
                self.assertNotIn(controller["v_Data"], result.stdout + result.stderr)
                (output,) = source.parent.glob("homepod-irestore-*.json")
                self.assertEqual(
                    parse_export(output.read_bytes()),
                    parse_export(json.dumps(dump(identity, accessory))),
                )
                output.unlink()

    def test_local_validation_rejects_unusable_exports_without_writing_or_disclosing_records(
        self,
    ):
        identity, accessory, _ = fixtures.export_fixture()
        controller, paired, _ = text_dump(identity, accessory)["General"]
        mismatch = labeled_record("private-id", bytes(64), "HomeKit Pairing Identity")
        for rows, code in (
            ([controller], "No accessory keys"),
            ([paired], "irestore_no_controller"),
            ([paired, mismatch], "irestore_controller_key_mismatch"),
            (
                [paired, record("private-id", bytes(64))],
                "irestore_controller_key_mismatch",
            ),
            (
                [
                    paired,
                    labeled_record("private-id", bytes(9), "HomeKit Pairing Identity"),
                ],
                "irestore_unsupported_key_format",
            ),
            (
                [controller, paired, record(accessory["accessory_id"], bytes(32))],
                "irestore_conflicting_records",
            ),
            ([controller, record("", bytes(32))], "irestore_invalid_records"),
            ([controller, {**paired, "v_Data": "!"}], "irestore_invalid_records"),
            ([controller, *([paired] * 65)], "64 accessory"),
            ([paired, *([controller] * 65)], "64 controller"),
        ):
            with self.subTest(code=code), TemporaryDirectory() as directory:
                source = Path(directory) / "keychain.json"
                write_export(source, rows)
                original = source.read_bytes()
                result = run_reducer(source, validate=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(code, result.stderr)
                self.assertEqual(result.stdout, "")
                for secret in (
                    "private-id",
                    controller["acct"],
                    controller["v_Data"],
                    paired["v_Data"],
                ):
                    self.assertNotIn(secret, result.stderr)
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(list(source.parent.glob("homepod-irestore-*.json")), [])

    def bluetooth_record(self):
        row = record("bluetooth-metadata", bytes(16))
        row["_fieldOrder"] += ",desc"
        row["_fieldTypes"] += ",[]uint8"
        row["desc"] = b64(b"BTLE HomeKit Accessory Identifier")
        return row

    def test_reduces_oversized_dump_to_an_importable_private_copy(self):
        source_identity, accessory, _ = fixtures.export_fixture()
        data = dump(source_identity, accessory, byte_group=True)
        data["General"][0] = dump(source_identity, accessory)["General"][0]
        expected = parse_export(json.dumps(data))
        data["Internet"] = [{"v_Data": "unrelated-synthetic-password" + "x" * MAX_RAW_IMPORT}]
        data["General"].append(record("unrelated-account", b"unrelated-key", group="other.group"))
        # This string resembles an encoded HomeKit group, but its declared type is string.
        data["General"].append(record("unrelated-lookalike", b"unrelated-key", group=b64(b"com.apple.hap.pairing")))
        data["General"].append(record("deleted-account", b"disposable-deleted-data", tomb=1))
        data["General"].append(self.bluetooth_record())
        raw = json.dumps(data).encode()
        with self.assertRaisesRegex(SafetyFailure, "credential_export_too_large"):
            parse_export(raw)

        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            source.write_bytes(raw)
            result = run_reducer(source)
            self.assertEqual(result.returncode, 0, result.stderr)
            (output,) = source.parent.glob("homepod-irestore-*.json")
            self.assertIn(output.name, result.stdout)
            self.assertEqual(source.read_bytes(), raw)
            self.assertEqual(parse_export(output.read_bytes()), expected)
            self.assertEqual(json.loads(output.read_bytes()), {"General": data["General"][:2]})
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertNotIn("unrelated-synthetic-password", result.stdout + result.stderr)
            again = run_reducer(source)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(len(list(source.parent.glob("homepod-irestore-*.json"))), 2)

    def test_invalid_empty_and_still_oversized_exports_never_create_output(self):
        large = dump()
        large["General"][0]["_wkey"] = "x" * MAX_RAW_IMPORT
        for raw, message in (
            ('{"General":["sensitive-synthetic-value"', "could not read"),
            ('{"General":[],"General":[]}', "could not read"),
            ('{"General":null}', "No HomeKit"),
            (json.dumps({"General": [record("deleted-account", b"disposable-deleted-data", tomb=1)]}), "No HomeKit"),
            (json.dumps({"General": [self.bluetooth_record()]}), "No HomeKit"),
            (json.dumps({"General": dump()["General"][1:]}), "no HomeKit controller identity"),
            (json.dumps(large), "6 MiB"),
        ):
            with self.subTest(message=message), TemporaryDirectory() as directory:
                source = Path(directory) / "keychain.json"
                source.write_text(raw, encoding="utf-8")
                result = run_reducer(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn("sensitive-synthetic-value", result.stdout + result.stderr)
                self.assertEqual(list(source.parent.iterdir()), [source])

    def test_accessory_only_export_needs_a_separate_controller_identity(self):
        identity, accessory, _ = fixtures.export_fixture()
        controller, paired, _ = text_dump(identity, accessory)["General"]
        rows = [paired]
        for index in range(30):
            identifier = ":".join(f"{n:02X}" for n in range(index, index + 6))
            rows.append(labeled_record(identifier, os.urandom(32).hex().encode(), "Paired HomeKit Accessory"))
        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            write_export(source, rows)
            with self.assertRaisesRegex(SafetyFailure, "^irestore_no_controller$"):
                parse_export(source.read_bytes())
            result = run_reducer(source)
            self.assertEqual(result.returncode, 1)
            self.assertIn("64 hexadecimal characters", result.stderr)
            self.assertIn("accessory public keys", result.stderr)
            self.assertIn("irestore_no_controller", result.stderr)
            self.assertEqual(list(source.parent.iterdir()), [source])

        other = labeled_record(accessory["accessory_id"], os.urandom(32).hex().encode(), "Paired HomeKit Accessory")
        content = combine_exports(rows, [other, controller])
        self.assertEqual(json.loads(content)["General"], [*rows, controller])
        credentials = parse_export(content)
        self.assertEqual(len(credentials["accessories"]), 31)
        self.assertEqual(credentials["controllers"], [identity])

    def test_ambiguous_raw_candidate_requires_an_accessory_only_copy(self):
        identity, accessory, _ = fixtures.export_fixture()
        controller, paired, _ = text_dump(identity, accessory)["General"]
        ambiguous = labeled_record("metadata", bytes(64), "Paired HomeKit Accessory")
        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            write_export(source, [paired, ambiguous])
            original = source.read_bytes()
            with self.assertRaisesRegex(SafetyFailure, "^irestore_no_controller$"):
                parse_export(original)
            result = run_reducer(source, [controller])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only confirmed accessory records", result.stderr)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(list(source.parent.glob("homepod-irestore-*.json")), [])
        expected = parse_export(json.dumps(dump(identity, accessory)))
        self.assertEqual(parse_export(combine_exports([paired], [controller])), expected)

    def test_controller_supplement_requires_live_records_and_never_replaces_an_identity(self):
        identity, accessory, _ = fixtures.export_fixture()
        controller, paired, bluetooth = text_dump(identity, accessory)["General"]
        deleted = {**controller, "tomb": 1}
        partial = {"_fieldOrder": "", "_fieldTypes": "", "_class": 6, "_version": 3}
        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            for rows in ([deleted, partial], [paired, deleted, partial]):
                write_export(source, rows)
                result = run_reducer(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("deleted controller", result.stderr)
                self.assertIn("empty record", result.stderr)
                self.assertNotIn(controller["acct"], result.stderr)
                self.assertNotIn(controller["v_Data"], result.stderr)
            write_export(source, [paired])
            result = run_reducer(source, [deleted, paired, bluetooth])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("deleted controller", result.stderr)
            self.assertIn("another administrator export", result.stderr)
            self.assertNotIn("--controller-from", result.stderr)
            self.assertEqual(list(source.parent.glob("homepod-irestore-*.json")), [])
            for rows, extra in (
                ([paired], [{**controller, "tomb": True}]),
                ([paired, controller], [controller]),
                ([], [controller]),
                ([record("metadata", bytes(36))], [controller]),
            ):
                write_export(source, rows)
                result = run_reducer(source, extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(source.parent.glob("homepod-irestore-*.json")), [])

    def test_reducer_keeps_text_keys_but_ignores_suffixed_bluetooth_metadata(self):
        identity, accessory, _ = fixtures.export_fixture()
        data = text_dump(identity, accessory)
        paired = data["General"][1]
        paired["_fieldOrder"] += ",desc"
        paired["_fieldTypes"] += ",string"
        paired["desc"] = "HomeKit Pairing Identity"
        metadata = labeled_record("other-record", b"x" * 36, "Unknown record")
        data["General"].append(metadata)
        expected = parse_export(json.dumps(dump(identity, accessory)))
        self.assertEqual(parse_export(json.dumps(data)), expected)
        with TemporaryDirectory() as directory:
            source = Path(directory) / "keychain.json"
            write_export(source, data["General"][1:])
            result = run_reducer(source)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no HomeKit controller identity", result.stderr)
            self.assertEqual(list(source.parent.iterdir()), [source])
            source.write_text(json.dumps(data), encoding="utf-8")
            result = run_reducer(source)
            self.assertEqual(result.returncode, 0, result.stderr)
            (output,) = source.parent.glob("homepod-irestore-*.json")
            self.assertEqual(json.loads(output.read_bytes()), {"General": [*data["General"][:2], metadata]})
            self.assertEqual(parse_export(output.read_bytes()), expected)

    def test_reducer_rejects_malformed_metadata_before_skipping_suffixed_bluetooth_row(self):
        identity, accessory, _ = fixtures.export_fixture()
        for change in (
            {"tomb": True},
            {"unexpected_field": "disposable"},
            {"_fieldTypes": "[]uint8,int64,string,[]uint8,[]uint8"},
            {"_fieldTypes": "[]uint8,int64,string,int64,[]uint8"},
        ):
            with TemporaryDirectory() as directory:
                data = text_dump(identity, accessory)
                data["General"][2].update(change)
                content = json.dumps(data).encode()
                with self.assertRaisesRegex(SafetyFailure, "^irestore_invalid_records$"):
                    parse_export(content)
                source = Path(directory) / "keychain.json"
                source.write_bytes(content)
                result = run_reducer(source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("could not read", result.stderr)
                self.assertEqual(list(source.parent.iterdir()), [source])

    def test_reducer_matches_direct_import_with_missing_or_inconsistent_pairing_labels(self):
        identity, accessory, _ = fixtures.export_fixture()
        expected = parse_export(json.dumps(dump(identity, accessory)))
        raw_controller = bytes.fromhex(identity["iOSDeviceLTPK"] + identity["iOSDeviceLTSK"])
        text_controller = f"{identity['iOSDeviceLTPK']}+{identity['iOSDeviceLTSK']}".encode()
        raw_accessory = bytes.fromhex(accessory["accessory_key"])
        conflicting = labeled_record(identity["iOSPairingId"], text_controller, "HomeKit Pairing Identity")
        conflicting["_fieldOrder"] += ",desc"
        conflicting["_fieldTypes"] += ",string"
        conflicting["desc"] = "Paired HomeKit Accessory: disposable"
        for controller in (
            record(identity["iOSPairingId"], text_controller),
            conflicting,
            labeled_record(identity["iOSPairingId"], text_controller, "\ud800", field="desc", byte_label=False),
            labeled_record(identity["iOSPairingId"], raw_controller, "Paired HomeKit Accessory: disposable"),
        ):
            paired = labeled_record(accessory["accessory_id"], raw_accessory, "HomeKit Pairing Identity")
            content = json.dumps({"General": [controller, paired]}).encode()
            self.assertEqual(parse_export(content), expected)
            with TemporaryDirectory() as directory:
                source = Path(directory) / "keychain.json"
                source.write_bytes(content)
                result = run_reducer(source)
                self.assertEqual(result.returncode, 0, result.stderr)
                (reduced,) = source.parent.glob("homepod-irestore-*.json")
                self.assertEqual(parse_export(reduced.read_bytes()), expected)


class IrestoreFlowTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.OnboardingTests.asyncSetUp
    asyncTearDown = fixtures.OnboardingTests.asyncTearDown
    flow_environment = fixtures.OnboardingTests.flow_environment
    finish_flow = fixtures.OnboardingTests.finish_flow
    flow = flow_fixtures.FlowLifecycleTests.flow

    def loaded_runtime(self, entry, records):
        async def accept_inventory(build, *, recovery=None, verified_checks=()):
            self.assertIsNone(recovery)
            saved = self.vault.records()
            self.hass.config_entries.async_update_entry(entry, data=build(saved))
            return saved

        return SimpleNamespace(
            stopped=False,
            records=records,
            is_blocked=lambda key: False,
            accept_inventory=AsyncMock(side_effect=accept_inventory),
        )

    async def test_large_paste_parses_off_loop_before_continuing_the_flow(self):
        loop = asyncio.get_running_loop()
        event_loop_thread = threading.get_ident()
        started, release = asyncio.Event(), threading.Event()
        data = dump(self.source, self.accessory)
        data["Internet"] = [{"v_Data": "x" * (MAX_RAW_IMPORT - 1024)}]
        content = "\ufeff" + json.dumps(data)
        self.assertGreater(len(content.encode("utf-8")), 2 * 1024 * 1024)

        def parse(value):
            if threading.get_ident() == event_loop_thread:
                started.set()
                return parse_export(value)
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(5))
            return parse_export(value)

        async with self.flow_environment():
            flow = self.flow()
            ready = AsyncMock(return_value={"type": "test"})
            with patch.object(config_flow, "parse_export", parse), patch.object(flow, "_credentials_ready", ready):
                submission = asyncio.create_task(flow.async_step_credential_export({"credential_export": content}))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    self.assertFalse(submission.done())
                    self.assertIsNone(flow._imported)
                    ready.assert_not_awaited()
                finally:
                    release.set()
                    await submission
            ready.assert_awaited_once()
            self.assertEqual(flow._imported, parse_export(json.dumps({"General": data["General"]})))

    async def test_aborted_or_cancelled_paste_cannot_stage_credentials(self):
        loop = asyncio.get_running_loop()
        for abort in (True, False):
            with self.subTest(abort=abort):
                started, release = asyncio.Event(), threading.Event()

                def parse(value):
                    loop.call_soon_threadsafe(started.set)
                    self.assertTrue(release.wait(5))
                    return parse_export(value)

                async with self.flow_environment():
                    flow = self.flow()
                    ready = AsyncMock()
                    content = json.dumps(dump(self.source, self.accessory)) if abort else "invalid"
                    with (
                        patch.object(config_flow, "parse_export", parse),
                        patch.object(flow, "_credentials_ready", ready),
                    ):
                        submission = asyncio.create_task(
                            flow.async_step_credential_export({"credential_export": content})
                        )
                        try:
                            await asyncio.wait_for(started.wait(), 2)
                            if abort:
                                flow.async_remove()
                            else:
                                for _ in range(2):
                                    submission.cancel()
                                    await asyncio.sleep(0)
                                    self.assertFalse(submission.done())
                            release.set()
                            with self.assertRaises(UnknownFlow if abort else asyncio.CancelledError):
                                await submission
                            if abort:
                                with self.assertRaises(UnknownFlow):
                                    await flow.async_step_credential_export()
                        finally:
                            release.set()
                            await asyncio.gather(submission, return_exceptions=True)
                    ready.assert_not_awaited()
                    self.assertIsNone(flow._imported)

    async def test_manual_credentials_wait_for_an_export_already_being_parsed(self):
        loop = asyncio.get_running_loop()
        parsing, release = asyncio.Event(), threading.Event()
        content = json.dumps(dump(self.source, self.accessory))
        expected = parse_export(content)

        def parse(value):
            if value == content:
                loop.call_soon_threadsafe(parsing.set)
                self.assertTrue(release.wait(5))
            return parse_export(value)

        async with self.flow_environment():
            flow = self.flow()
            ready = AsyncMock(return_value={"type": "test"})
            manual = None
            with (
                patch.object(config_flow, "parse_export", side_effect=parse) as parser,
                patch.object(flow, "_credentials_ready", ready),
            ):
                export = asyncio.create_task(flow.async_step_credential_export({"credential_export": content}))
                try:
                    await asyncio.wait_for(parsing.wait(), 2)
                    manual = asyncio.create_task(
                        flow.async_step_credential_manual(
                            {
                                "controller_id": "other-disposable-owner",
                                "controller_private_key": self.source["iOSDeviceLTSK"],
                            }
                        )
                    )
                    await asyncio.sleep(0)
                    self.assertFalse(manual.done())
                    self.assertIsNone(flow._imported)
                finally:
                    release.set()
                    await asyncio.gather(export, *([manual] if manual else []))
            parser.assert_called_once_with(content)
            self.assertEqual(flow._imported, expected)

    async def test_credential_refresh_preserves_submission_and_does_not_replay_discovery(self):
        manager = self.hass.config_entries.flow
        started, release = asyncio.Event(), asyncio.Event()
        discovered = {self.target["accessory_id"]: {"name": "Disposable HomePod"}}

        async def discover(_hass):
            started.set()
            await release.wait()
            return discovered

        async with self.flow_environment():
            with (
                patch(
                    "homeassistant.config_entries._async_get_flow_handler",
                    AsyncMock(return_value=config_flow.HomePodSensorLinkFlow),
                ),
                patch.object(config_flow, "discover_devices", AsyncMock(return_value={})),
            ):
                result = await manager.async_init(config_flow.DOMAIN, context={"source": "user"})
            flow_id = result["flow_id"]
            self.assertEqual(result["step_id"], "no_devices")
            async with self.vault.lock:
                navigation = asyncio.create_task(manager.async_configure(flow_id, {"next_step_id": "import_missing"}))
                await asyncio.sleep(0)
                stale_menu = asyncio.create_task(manager.async_configure(flow_id))
                await asyncio.sleep(0)
            for result in await asyncio.gather(navigation, stale_menu):
                self.assertEqual(result["step_id"], "credential_export")
            async with self.vault.lock:
                invalid = asyncio.create_task(manager.async_configure(flow_id, {"credential_export": "invalid"}))
                await asyncio.sleep(0)
                stale_refresh = asyncio.create_task(manager.async_configure(flow_id))
                await asyncio.sleep(0)
            for result in await asyncio.gather(invalid, stale_refresh):
                self.assertEqual(result["errors"], {"base": "invalid_credential_export"})
            with patch.object(config_flow, "discover_devices", side_effect=discover) as lookup:
                async with self.vault.lock:
                    initial_refresh = asyncio.create_task(manager.async_configure(flow_id))
                    await asyncio.sleep(0)
                    first = asyncio.create_task(
                        manager.async_configure(
                            flow_id, {"credential_export": json.dumps(dump(self.source, self.accessory))}
                        )
                    )
                    await asyncio.sleep(0)
                refresh = None
                try:
                    self.assertEqual((await initial_refresh)["step_id"], "credential_export")
                    await asyncio.wait_for(started.wait(), 2)
                    refresh = asyncio.create_task(manager.async_configure(flow_id))
                    await asyncio.sleep(0)
                    self.assertFalse(refresh.done())
                finally:
                    release.set()
                    results = await asyncio.gather(first, *([refresh] if refresh else []))
                self.assertEqual([result["step_id"] for result in results], ["devices", "devices"])
                lookup.assert_awaited_once()
            result = await manager.async_configure(flow_id, {"devices": list(discovered)})
            self.assertEqual(result["step_id"], "policy")
            manager.async_abort(flow_id)

    async def test_cancelled_request_retrieves_parser_error_completed_before_drain(self):
        worker = asyncio.get_running_loop().create_future()
        async with self.flow_environment():
            flow = self.flow()
            with patch.object(self.hass, "async_add_executor_job", return_value=worker) as executor:
                submission = asyncio.create_task(flow.async_step_credential_export({"credential_export": "invalid"}))
                await asyncio.sleep(0)
                executor.assert_called_once()
                submission.cancel()
                worker.set_exception(importer.CredentialExportError("invalid_credential_export"))
                try:
                    with self.assertRaises(asyncio.CancelledError):
                        await submission
                    self.assertFalse(worker._log_traceback)
                finally:
                    worker.exception()
            self.assertIsNone(flow._imported)

    async def test_handlers_waiting_for_access_return_the_new_step(self):
        async with self.flow_environment():
            for name in (
                "devices",
                "discovery_failed",
                "import_missing",
                "import_matches",
                "finish_import",
                "policy",
                "reauth_confirm",
                "transition",
            ):
                flow = self.flow()
                flow.cur_step = flow.async_show_form(step_id="credential_export")
                current = flow.async_show_form(step_id="transition")
                async with self.vault.lock:
                    delayed = asyncio.create_task(getattr(flow, f"async_step_{name}")())
                    await asyncio.sleep(0)
                    flow.cur_step = current
                self.assertIs(await delayed, current)

    async def test_device_search_checks_current_step_after_cleanup(self):
        async with self.flow_environment():
            flow = self.flow()
            flow.cur_step = flow.async_show_form(step_id="devices")
            current = flow.async_show_form(step_id="credential_export")

            async def finish_cleanup(_hass):
                flow.cur_step = current
                return True

            with (
                patch.object(config_flow, "async_finish_removed_entry_cleanup", side_effect=finish_cleanup),
                patch.object(config_flow, "discover_devices", AsyncMock()) as discover,
            ):
                self.assertIs(await flow.async_step_devices(), current)
            discover.assert_not_awaited()

    async def test_credential_and_policy_requests_cannot_replace_inflight_preparation(self):
        async with self.flow_environment():
            flow = self.flow()
            flow._selected = [self.target["accessory_id"]]
            flow._recovery_ids = list(flow._selected)
            preparation = asyncio.get_running_loop().create_future()
            flow._task = preparation
            try:
                for name, payload in (
                    ("credential_export", {"credential_export": "invalid"}),
                    ("credential_manual", {"controller_id": "ignored"}),
                    ("policy", {"recovery_devices": []}),
                ):
                    result = await getattr(flow, f"async_step_{name}")(payload)
                    self.assertEqual(result["type"], FlowResultType.SHOW_PROGRESS)
                    self.assertIs(result["progress_task"], preparation)
                self.assertEqual(flow._recovery_ids, flow._selected)
                self.assertIsNone(flow._imported)
            finally:
                preparation.cancel()

    async def test_returning_parse_uses_flow_step_advanced_during_the_worker(self):
        worker = asyncio.get_running_loop().create_future()
        async with self.flow_environment():
            flow = self.flow()
            flow.cur_step = flow.async_show_form(step_id="credential_export")
            current = flow.async_show_form(step_id="policy")
            with patch.object(self.hass, "async_add_executor_job", return_value=worker) as executor:
                submission = asyncio.create_task(flow.async_step_credential_export({"credential_export": "disposable"}))
                await asyncio.sleep(0)
                executor.assert_called_once()
                flow.cur_step = current
                worker.set_result(parse_export(json.dumps(dump(self.source, self.accessory))))
                self.assertIs(await submission, current)
            self.assertIsNone(flow._imported)

    async def test_directed_discovery_respects_a_new_step_and_discards_on_shutdown(self):
        async with self.flow_environment():
            for shutdown in (False, True):
                flow = self.flow()
                flow._action = config_flow.CredentialAction.TRANSITION
                flow.cur_step = flow.async_show_form(step_id="credential_export")
                current = flow.async_show_form(step_id="policy")
                content = json.dumps(dump(self.source, self.accessory))
                previous_state = self.hass.state

                async def discover(_hass, *, hosts):
                    if shutdown:
                        self.hass.set_state(CoreState.stopping)
                    else:
                        flow.cur_step = current
                    return {}

                try:
                    with patch.object(config_flow, "discover_devices", side_effect=discover):
                        request = flow.async_step_credential_export({"credential_export": content})
                        if shutdown:
                            with self.assertRaises(UnknownFlow):
                                await request
                            self.assertIsNone(flow._imported)
                        else:
                            self.assertIs(await request, current)
                        self.assertFalse(hasattr(flow, "_task"))
                finally:
                    self.hass.set_state(previous_state)

    async def test_cancelling_client_keeps_credentials_if_preparation_already_owns_them(self):
        started = asyncio.Event()
        preparation = asyncio.get_running_loop().create_future()
        async with self.flow_environment():
            flow = self.flow()

            async def ready():
                flow._task = preparation
                started.set()
                await asyncio.Future()

            with patch.object(flow, "_credentials_ready", side_effect=ready):
                submission = asyncio.create_task(
                    flow.async_step_credential_export(
                        {"credential_export": json.dumps(dump(self.source, self.accessory))}
                    )
                )
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    submission.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await submission
                    self.assertIsNotNone(flow._imported)
                finally:
                    submission.cancel()
                    preparation.cancel()
                    await asyncio.gather(submission, return_exceptions=True)

    async def test_cancelled_discovery_does_not_stage_credentials_for_next_post(self):
        started = asyncio.Event()

        async def discover(_hass):
            started.set()
            await asyncio.Future()

        async with self.flow_environment():
            flow = self.flow()
            with patch.object(config_flow, "discover_devices", side_effect=discover) as lookup:
                submission = asyncio.create_task(
                    flow.async_step_credential_export(
                        {"credential_export": json.dumps(dump(self.source, self.accessory))}
                    )
                )
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    submission.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await submission
                finally:
                    if not submission.done():
                        submission.cancel()
                        await asyncio.gather(submission, return_exceptions=True)
                self.assertIsNone(flow._imported)
                result = await flow.async_step_credential_export({"credential_export": "invalid"})
                self.assertEqual(result["errors"], {"base": "invalid_credential_export"})
                lookup.assert_awaited_once()

    async def test_stale_device_search_cannot_discard_a_credential_submission(self):
        loop = asyncio.get_running_loop()
        old_started, old_release, parsing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        parse_release = threading.Event()
        discovered = {self.target["accessory_id"]: {"name": "Disposable HomePod"}}
        calls = 0

        async def discover(_hass):
            nonlocal calls
            calls += 1
            if calls == 1:
                old_started.set()
                await old_release.wait()
            return discovered

        def parse(value):
            loop.call_soon_threadsafe(parsing.set)
            self.assertTrue(parse_release.wait(5))
            return parse_export(value)

        async with self.flow_environment():
            manager = self.hass.config_entries.flow
            with (
                patch(
                    "homeassistant.config_entries._async_get_flow_handler",
                    AsyncMock(return_value=config_flow.HomePodSensorLinkFlow),
                ),
                patch.object(config_flow, "discover_devices", AsyncMock(return_value={})),
            ):
                initial = await manager.async_init(config_flow.DOMAIN, context={"source": "user"})
            flow_id = initial["flow_id"]
            with (
                patch.object(config_flow, "discover_devices", side_effect=discover),
                patch.object(config_flow, "parse_export", side_effect=parse),
            ):
                scan = asyncio.create_task(manager.async_configure(flow_id, {"next_step_id": "devices"}))
                submission = None
                try:
                    await asyncio.wait_for(old_started.wait(), 2)
                    await manager.async_configure(flow_id, {"next_step_id": "import_missing"})
                    content = json.dumps(dump(self.source, self.accessory))
                    submission = asyncio.create_task(manager.async_configure(flow_id, {"credential_export": content}))
                    await asyncio.wait_for(parsing.wait(), 2)
                    old_release.set()
                    self.assertEqual((await scan)["step_id"], "credential_export")
                    parse_release.set()
                    self.assertEqual((await submission)["step_id"], "devices")
                    self.assertEqual(manager._progress[flow_id]._imported, parse_export(content))
                finally:
                    old_release.set()
                    parse_release.set()
                    await asyncio.gather(scan, *([submission] if submission else []), return_exceptions=True)
            manager.async_abort(flow_id)

    async def test_export_completed_during_ha_shutdown_cannot_start_preparation(self):
        loop = asyncio.get_running_loop()
        parsing, stopping, stop_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        parse_release = threading.Event()

        def parse(value):
            loop.call_soon_threadsafe(parsing.set)
            self.assertTrue(parse_release.wait(5))
            return parse_export(value)

        async def hold_stop(_event):
            stopping.set()
            await stop_release.wait()

        async with self.flow_environment():
            manager = self.hass.config_entries.flow
            with patch(
                "homeassistant.config_entries._async_get_flow_handler",
                AsyncMock(return_value=config_flow.HomePodSensorLinkFlow),
            ):
                result = await manager.async_init(config_flow.DOMAIN, context={"source": "user"})
            flow_id = result["flow_id"]
            await manager.async_configure(flow_id, {"devices": [self.target["accessory_id"]]})
            await manager.async_configure(flow_id, {"recovery_devices": []})
            await manager.async_configure(flow_id, {"next_step_id": "credential_export"})
            flow = manager._progress[flow_id]
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, hold_stop)
            content = json.dumps(dump(self.source, self.accessory))
            with patch.object(config_flow, "parse_export", side_effect=parse):
                submission = self.hass.async_create_task(
                    manager.async_configure(flow_id, {"credential_export": content}), eager_start=False
                )
                shutdown = None
                try:
                    await asyncio.wait_for(parsing.wait(), 2)
                    shutdown = asyncio.create_task(self.hass.async_stop(force=True))
                    await asyncio.wait_for(stopping.wait(), 2)
                    parse_release.set()
                    with self.assertRaises(UnknownFlow):
                        await asyncio.wait_for(submission, 2)
                finally:
                    parse_release.set()
                    stop_release.set()
                    await asyncio.gather(submission, *([shutdown] if shutdown else []), return_exceptions=True)
            self.assertFalse(hasattr(flow, "_task"))
            self.assertIsNone(flow._imported)

    async def test_abort_during_directed_discovery_cannot_start_onboarding(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def discover(_hass, *, hosts):
            started.set()
            await release.wait()
            return {}

        async with self.flow_environment():
            flow = self.flow()
            flow._action = config_flow.CredentialAction.TRANSITION
            with patch.object(config_flow, "discover_devices", side_effect=discover):
                submission = asyncio.create_task(
                    flow.async_step_credential_export(
                        {"credential_export": json.dumps(dump(self.source, self.accessory))}
                    )
                )
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    flow.async_remove()
                    release.set()
                    with self.assertRaises(UnknownFlow):
                        await submission
                finally:
                    release.set()
                    await asyncio.gather(submission, return_exceptions=True)
            self.assertFalse(hasattr(flow, "_task"))
            self.assertEqual(self.vault.records(), {})

    async def test_specific_export_errors_keep_the_form_empty(self):
        paired = text_dump(self.source, self.accessory)["General"][1]
        unsupported = text_dump(self.source, self.accessory)
        unsupported["General"][0]["v_Data"] = b64(b"unsupported key")
        mismatched = text_dump(self.source, self.accessory)
        mismatched["General"][0]["v_Data"] = b64(bytes(64))
        conflicting = text_dump(self.source, self.accessory)
        conflicting["General"].append(record(self.accessory["accessory_id"], bytes(32)))
        async with self.flow_environment():
            flow = self.flow()
            for raw, reason in (
                (json.dumps({"General": []}), "irestore_no_controller"),
                (json.dumps({"General": [paired]}), "irestore_no_controller"),
                (json.dumps(unsupported), "irestore_unsupported_key_format"),
                (json.dumps(mismatched), "irestore_controller_key_mismatch"),
                (json.dumps(conflicting), "irestore_conflicting_records"),
                ("é" * (MAX_RAW_IMPORT // 2 + 1), "credential_export_too_large"),
                (
                    "Account,Password,App / Group\ndisposable,16 bytes (binary),com.apple.hap.pairing\n",
                    "credential_export_binary_placeholder",
                ),
            ):
                payload = {"credential_export": raw}
                result = await flow.async_step_credential_export(payload)
                self.assertEqual(result["errors"], {"base": reason})
                self.assertEqual(payload, {})
                self.assertIsNone(flow._imported)
                self.assertNotIn("default", str(result["data_schema"].schema))
                self.assertNotIn(self.source["iOSDeviceLTSK"], str(result))

    async def test_large_text_encoded_dump_uses_form_and_retains_only_normalized_hap_state(self):
        manager = self.hass.config_entries.flow
        data = text_dump(self.source, self.accessory)
        expected = parse_export(json.dumps(dump(self.source, self.accessory, byte_account=True, byte_group=True)))
        data["Internet"] = [{"v_Data": "UNRELATED-PRIVATE-PASSWORD" + "x" * (3 * 1024 * 1024)}]
        content = json.dumps(data)
        self.assertGreater(len(content.encode("utf-8")), 2 * 1024 * 1024)
        async with self.flow_environment():
            with patch(
                "homeassistant.config_entries._async_get_flow_handler",
                AsyncMock(return_value=config_flow.HomePodSensorLinkFlow),
            ):
                result = await manager.async_init(config_flow.DOMAIN, context={"source": "user"})
            flow_id = result["flow_id"]
            flow = manager._progress[flow_id]
            await manager.async_configure(flow_id, {"devices": [self.target["accessory_id"]]})
            await manager.async_configure(flow_id, {"recovery_devices": [self.target["accessory_id"]]})
            await manager.async_configure(flow_id, {"next_step_id": "credential_export"})
            for export, reason in (
                ('{"General":"PRIVATE-INVALID"', "invalid_credential_export"),
                ('{"General":"PRIVATE-INVALID"}', "irestore_invalid_records"),
            ):
                result = await manager.async_configure(flow_id, {"credential_export": export})
                self.assertEqual(result["errors"], {"base": reason})
                self.assertNotIn("PRIVATE-INVALID", str(vars(flow)))
                self.assertIsNone(flow._imported)
            with patch.object(
                flow, "_begin", AsyncMock(return_value=flow.async_show_menu(step_id="credentials", menu_options=[]))
            ):
                result = await manager.async_configure(flow_id, {"credential_export": content})
            self.assertEqual(result["type"], FlowResultType.MENU)
            self.assertEqual(flow._imported, expected)
            self.assertNotIn("UNRELATED-PRIVATE-PASSWORD", str(vars(flow)))
            self.assertNotIn("_fieldOrder", str(vars(flow)))
            self.assertNotIn(self.source["iOSDeviceLTSK"], str(result))
            self.assertEqual(self.vault.records(), {})
            manager.async_abort(flow_id)
            self.assertIsNone(flow._imported)

    async def test_selected_device_only_persists_validated_source_and_user_identity(self):
        flow = self.flow()
        data = text_dump(self.source, self.accessory)
        data["General"].insert(0, {"_fieldOrder": "", "_fieldTypes": "", "_class": 6, "_version": 3})
        data["General"].append(record("unselected-accessory", b"a" * 32))
        data["General"].append(record("unrelated-account", b"UNRELATED-PRIVATE-PASSWORD", group="other.group"))
        async with self.flow_environment() as backend:
            await flow.async_step_user()
            await flow.async_step_devices({"devices": [self.target["accessory_id"]]})
            await flow.async_step_policy({"recovery_devices": [self.target["accessory_id"]]})
            payload = {"credential_export": json.dumps(data)}
            result = await self.finish_flow(flow, await flow.async_step_credential_export(payload))
            self.assertEqual(payload, {})
            self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
            saved = list(self.vault.records().values())
            self.assertEqual(len(saved), 1)
            target = saved[0]["target"]
            self.assertEqual(target["accessory_id"], self.target["accessory_id"])
            self.assertEqual(target["source"], self.source)
            self.assertEqual(target["ha_permissions"], 0)
            backend.inspect_recovery.assert_awaited_once()
            backend.read_ha.assert_awaited_once()
            backend.restore_missing.assert_not_called()
            self.assertIsNone(flow._imported)
            diagnostics = await async_get_config_entry_diagnostics(self.hass, SimpleNamespace())
            stored = "".join(p.read_text() for p in Path(self.directory.name).rglob("*.json"))
            for text in (stored, json.dumps(result["data"]), json.dumps(diagnostics), str(vars(flow))):
                self.assertNotIn("unselected-accessory", text)
                self.assertNotIn("UNRELATED-PRIVATE-PASSWORD", text)
                self.assertNotIn("_fieldOrder", text)

    async def test_missing_accessory_record_has_specific_error_when_resuming(self):
        flow = self.flow()
        identifier = self.target["accessory_id"]
        async with self.flow_environment() as backend:
            await flow.async_step_user()
            await flow.async_step_devices({"devices": [identifier]})
            await flow.async_step_policy({"recovery_devices": [identifier]})
            result = await self.finish_flow(
                flow,
                await flow.async_step_credential_manual(
                    {
                        "controller_id": self.source["iOSPairingId"],
                        "controller_private_key": self.source["iOSDeviceLTSK"],
                    }
                ),
            )
            self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
            config = fixtures.entry(result["data"])
            records = self.vault.records()
            (key,) = result["data"]["device_keys"]
            self.assertEqual(records[key]["phase"], "needs_credentials")
            self.assertEqual(records[key]["error"], "accessory_pin_required")
            backend.inspect_recovery.assert_not_called()
            backend.restore_missing.assert_not_called()

            self.hass.config_entries._entries[config.entry_id] = config
            config.runtime_data = self.loaded_runtime(config, records)
            manage_flow = self.flow("reconfigure", config)
            await manage_flow.async_step_manage({"device": key})
            form = await manage_flow.async_step_manage_resume()
            self.assertEqual(form["errors"], {"base": "accessory_pin_required"})
            self.assertEqual((await manage_flow.async_step_manage_resume({}))["step_id"], "credentials")

    async def test_split_export_reaches_setup_with_original_pin_and_supplemental_controller(self):
        controller, paired, _ = text_dump(self.source, self.accessory)["General"]

        content = await asyncio.to_thread(combine_exports, [paired], [controller])
        async with self.flow_environment() as backend:
            flow = self.flow()
            await flow.async_step_user()
            flow._selected = flow._recovery_ids = [self.target["accessory_id"]]
            result = await self.finish_flow(
                flow, await flow.async_step_credential_export({"credential_export": content})
            )
            self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
            trial = backend.inspect_recovery.await_args.args[0]
            self.assertEqual(trial["accessory_key"], self.accessory["accessory_key"])
            self.assertEqual(trial["source"], self.source)
            backend.read_ha.assert_awaited()

    async def test_import_cannot_bypass_existing_administrator_permission_validation(self):
        flow = self.flow()
        backend = SimpleNamespace(inspect_recovery=AsyncMock(side_effect=SafetyFailure("source_not_admin")))
        async with self.flow_environment(backend):
            await flow.async_step_user()
            flow._selected = flow._recovery_ids = [self.target["accessory_id"]]
            result = await self.finish_flow(
                flow,
                await flow.async_step_credential_export(
                    {"credential_export": json.dumps(dump(self.source, self.accessory))}
                ),
            )
        self.assertEqual(result["reason"], "verification_failed")
        self.assertEqual(self.vault.records(), {})
        backend.read_ha.assert_not_called()
        backend.restore_missing.assert_not_called()
        self.assertIsNone(flow._imported)

    async def test_export_adds_only_verified_homepods_and_reimport_skips_existing_pins(self):
        ready = self.target["accessory_id"]
        deferred = "disposable-deferred"
        missing = "disposable-missing"
        offline = "disposable-offline"
        first_selection = [ready, missing, deferred, offline]
        found = {identifier: {"name": identifier} for identifier in first_selection}
        data = text_dump(self.source, self.accessory)
        for device in (deferred, offline):
            data["General"].append(labeled_record(device, bytes(32), "Paired HomeKit Accessory: disposable"))
        content = json.dumps(data)

        async def inspect(target):
            if target["accessory_id"] == deferred:
                raise SafetyFailure("source_not_admin")
            if target["accessory_id"] == offline:
                raise OSError()
            return {"recovery_admin_verified": True}

        async with self.flow_environment() as backend:
            with patch.object(config_flow, "discover_devices", AsyncMock(return_value=found)):
                first = self.flow()
                await first.async_step_user()
                await first.async_step_devices({"devices": first_selection})
                await first.async_step_policy({"recovery_devices": first_selection})
                backend.inspect_recovery.side_effect = inspect
                result = await self.finish_flow(
                    first, await first.async_step_credential_export({"credential_export": content})
                )
                self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
                (first_key,) = result["data"]["device_keys"]
                records = self.vault.records()
                self.assertEqual(set(records), {first_key})
                original = records[first_key]
                self.assertEqual(original["target"]["accessory_id"], ready)

                entry = fixtures.entry(result["data"])
                self.hass.config_entries._entries[entry.entry_id] = entry
                entry.runtime_data = self.loaded_runtime(entry, records)
                backend.inspect_recovery.reset_mock(side_effect=True)
                second = self.flow("reconfigure", entry)
                await second.async_step_devices({"devices": [ready, deferred, missing]})
                await second.async_step_policy({"recovery_devices": [deferred]})
                result = await self.finish_flow(
                    second, await second.async_step_credential_export({"credential_export": content})
                )
                self.assertEqual(result["reason"], "reconfigure_successful")
                self.assertEqual(len(entry.data["device_keys"]), 2)
                records = self.vault.records()
                self.assertEqual(records[first_key], original)
                self.assertEqual({record["target"]["accessory_id"] for record in records.values()}, {ready, deferred})
                backend.inspect_recovery.assert_awaited_once()
                self.assertEqual(backend.inspect_recovery.await_args.args[0]["accessory_id"], deferred)

                repeated = self.flow("reconfigure", entry)
                await repeated.async_step_devices({"devices": [ready, deferred]})
                await repeated.async_step_policy({"recovery_devices": []})
                result = await self.finish_flow(
                    repeated, await repeated.async_step_credential_export({"credential_export": content})
                )
                self.assertEqual(result["reason"], "import_already_managed")
                self.assertEqual(self.vault.records(), records)
                entry.runtime_data.accept_inventory.assert_awaited_once()
                backend.inspect_recovery.assert_awaited_once()
                backend.restore_missing.assert_not_called()

    async def test_active_homepods_make_a_repeat_export_a_read_only_noop(self):
        record = deepcopy(self.record)
        record.update(phase="active", commissioned=True)
        record.pop("authorised_boot")
        await self.vault.put(self.key, record)
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        content = json.dumps(text_dump(self.source, self.accessory))

        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", entry)
            self.assertEqual((await flow.async_step_devices())["step_id"], "no_devices")
            await flow.async_step_import_missing()
            result = await flow.async_step_credential_export({"credential_export": content})
            self.assertEqual(result["reason"], "import_already_managed")
            self.assertIsNone(flow._imported)

            directed = {
                self.target["accessory_id"]: {
                    **self.source,
                    "AccessoryPairingID": self.target["accessory_id"],
                    "AccessoryLTPK": self.target["accessory_key"],
                    "AccessoryIP": "192.0.2.1",
                }
            }
            for source, payload in (("irestore", content), ("address hint", json.dumps(directed))):
                with (
                    self.subTest(source=source),
                    patch.object(config_flow, "discover_devices", AsyncMock()) as discover,
                ):
                    flow = self.flow("reconfigure", entry)
                    await flow.async_step_credentials()
                    result = await flow.async_step_credential_export({"credential_export": payload})
                    self.assertEqual(result["reason"], "import_already_managed")
                    self.assertIsNone(flow._imported)
                    self.assertEqual(flow._discovery_hosts, [])
                    discover.assert_not_awaited()

            different = deepcopy(self.accessory)
            different["accessory_key"] = bytes(32).hex()
            controller_only = {"General": text_dump(self.source, self.accessory)["General"][:1]}
            for data in (text_dump(self.source, different), controller_only):
                flow = self.flow("reconfigure", entry)
                await flow.async_step_credentials()
                result = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                self.assertEqual(result["step_id"], "no_devices")
        backend.inspect_recovery.assert_not_called()
        self.assertEqual(self.vault.records(), {self.key: record})

    async def test_repeat_mixed_export_can_finish_without_changes_or_search_again(self):
        record = deepcopy(self.record)
        record.update(phase="active", commissioned=True)
        record.pop("authorised_boot")
        await self.vault.put(self.key, record)
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        data = text_dump(self.source, self.accessory)
        data["General"].extend(
            (
                labeled_record("disposable-tv", b"a" * 64, "Paired HomeKit Accessory"),
                labeled_record("disposable-socket", b"b" * 64, "Paired HomeKit Accessory"),
                labeled_record("other-record", b"x" * 36, "Unknown record"),
            )
        )
        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", entry)
            await flow.async_step_credentials()
            choices = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
            self.assertEqual(choices["step_id"], "import_matches")
            self.assertEqual(choices["menu_options"], ["devices", "import_missing", "finish_import"])
            self.assertEqual((await flow.async_step_devices())["step_id"], "import_matches")
            self.assertIsNotNone(flow._imported)
            result = await flow.async_step_finish_import()
            self.assertEqual(result["reason"], "import_already_managed")
            self.assertIsNone(flow._imported)
        backend.inspect_recovery.assert_not_called()
        self.assertEqual(self.vault.records(), {self.key: record})

    async def test_entry_removed_during_export_discovery_discards_staged_credentials(self):
        entry = fixtures.entry({"device_keys": []})
        self.hass.config_entries._entries[entry.entry_id] = entry
        identifier = self.target["accessory_id"]
        exported = {
            identifier: {
                **self.source,
                "AccessoryPairingID": identifier,
                "AccessoryLTPK": self.target["accessory_key"],
                "AccessoryIP": "192.0.2.1",
            }
        }

        async def remove_entry(_hass, *, hosts):
            self.assertEqual(hosts, ["192.0.2.1"])
            del self.hass.config_entries._entries[entry.entry_id]
            return {}

        async with self.flow_environment() as backend:
            with patch.object(config_flow, "discover_devices", remove_entry):
                flow = self.flow("reconfigure", entry)
                result = await flow.async_step_credential_export({"credential_export": json.dumps(exported)})
                self.assertEqual(result["reason"], "verification_failed")
                self.assertIsNone(flow._imported)
                self.assertEqual(flow._discovery_hosts, [])
        backend.inspect_recovery.assert_not_called()
        self.assertEqual(self.vault.records(), {})

    async def test_export_for_removed_entry_skips_discovery(self):
        removed = fixtures.entry({"device_keys": [self.key]})
        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", removed)
            with patch.object(config_flow, "discover_devices", AsyncMock()) as discover:
                result = await flow.async_step_credential_export(
                    {"credential_export": json.dumps(text_dump(self.source, self.accessory))}
                )
            self.assertEqual(result["reason"], "verification_failed")
            self.assertIsNone(flow._imported)
            self.assertEqual(flow._discovery_hosts, [])
            discover.assert_not_awaited()
            backend.inspect_recovery.assert_not_awaited()

    async def test_export_rechecks_whether_device_became_managed_during_discovery(self):
        entry = fixtures.entry({"device_keys": []})
        self.hass.config_entries._entries[entry.entry_id] = entry
        record = {**self.record, "phase": "active", "commissioned": True}
        record.pop("authorised_boot")

        async def discover(_hass):
            await self.vault.put(self.key, record)
            self.hass.config_entries.async_update_entry(entry, data={"device_keys": [self.key]})
            return {}

        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", entry)
            with patch.object(config_flow, "discover_devices", side_effect=discover) as browse:
                result = await flow.async_step_credential_export(
                    {"credential_export": json.dumps(text_dump(self.source, self.accessory))}
                )
            self.assertEqual(result["reason"], "import_already_managed")
            self.assertIsNone(flow._imported)
            browse.assert_awaited_once()
            backend.inspect_recovery.assert_not_awaited()
            self.assertEqual(self.vault.records(), {self.key: record})

    async def test_finish_mixed_export_rechecks_that_a_matching_homepod_is_still_managed(self):
        record = deepcopy(self.record)
        record.update(phase="active", commissioned=True)
        record.pop("authorised_boot")
        data = text_dump(self.source, self.accessory)
        data["General"].append(labeled_record("disposable-unresolved", bytes(32), "Paired HomeKit Accessory"))

        async with self.flow_environment() as backend:
            for changed in ("removed_device", "removed_entry", "unloading"):
                await self.vault.put(self.key, record)
                entry = fixtures.entry({"device_keys": [self.key]})
                self.hass.config_entries._entries[entry.entry_id] = entry
                flow = self.flow("reconfigure", entry)
                result = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                self.assertEqual(result["step_id"], "import_matches")
                if changed == "unloading":
                    entry._async_set_state(self.hass, ConfigEntryState.UNLOAD_IN_PROGRESS, None)
                else:
                    await self.vault.remove(self.key)
                if changed == "removed_entry":
                    del self.hass.config_entries._entries[entry.entry_id]
                elif changed == "removed_device":
                    self.hass.config_entries.async_update_entry(entry, data={"device_keys": []})
                result = await flow.async_step_finish_import()
                self.assertEqual(result["reason"], "verification_failed")
                self.assertIsNone(flow._imported)
        backend.inspect_recovery.assert_not_called()

    async def test_repeat_export_rejects_vault_pins_that_differ_from_configured_pins(self):
        record = deepcopy(self.record)
        record.update(phase="active", commissioned=True)
        record.pop("authorised_boot")
        original_pin = fixtures.public_targets([record["target"]])[0]
        entry = fixtures.entry({"device_keys": [self.key], "pins": {self.key: original_pin}})
        self.hass.config_entries._entries[entry.entry_id] = entry

        changed_accessory = deepcopy(self.accessory)
        changed_accessory["accessory_key"] = bytes(32).hex()
        record["target"]["accessory_key"] = changed_accessory["accessory_key"]
        record["target"]["pairing"]["AccessoryLTPK"] = changed_accessory["accessory_key"]
        await self.vault.put(self.key, record)
        repeat = text_dump(self.source, changed_accessory)
        mixed = deepcopy(repeat)
        mixed["General"].append(labeled_record("disposable-unresolved", bytes(32), "Paired HomeKit Accessory"))
        async with self.flow_environment() as backend:
            for name, export, discovery_calls in (("repeat", repeat, 0), ("mixed", mixed, 1)):
                with (
                    self.subTest(export=name),
                    patch.object(config_flow, "discover_devices", AsyncMock(return_value={})) as discover,
                ):
                    flow = self.flow("reconfigure", entry)
                    result = await flow.async_step_credential_export({"credential_export": json.dumps(export)})
                    self.assertEqual(result["reason"], "verification_failed")
                    self.assertIsNone(flow._imported)
                    self.assertEqual(discover.await_count, discovery_calls)
        backend.inspect_recovery.assert_not_called()
        self.assertEqual(entry.data["pins"][self.key], original_pin)

    async def test_selected_repeat_rechecks_that_the_prepared_match_is_still_managed(self):
        await self.vault.put(self.key, self.record)
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        identifier = self.target["accessory_id"]
        content = json.dumps(text_dump(self.source, self.accessory))

        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", entry)
            await flow.async_step_devices({"devices": [identifier]})
            await flow.async_step_policy({"recovery_devices": []})
            with patch.object(flow, "async_step_verify", AsyncMock()):
                await flow.async_step_credential_export({"credential_export": content})
            await flow._task
            await self.vault.remove(self.key)
            self.hass.config_entries.async_update_entry(entry, data={"device_keys": []})
            result = await flow.async_step_finish()
            self.assertEqual(result["reason"], "verification_failed")
        backend.inspect_recovery.assert_not_called()

    async def test_unprepared_selection_does_not_report_that_the_import_is_already_managed(self):
        ready = self.target["accessory_id"]
        new = "disposable-new-homepod"
        record = deepcopy(self.record)
        record.update(phase="active", commissioned=True)
        record.pop("authorised_boot")
        await self.vault.put(self.key, record)
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        found = {identifier: {"name": identifier} for identifier in (ready, new)}
        async with self.flow_environment() as backend:
            with (
                patch.object(config_flow, "discover_devices", AsyncMock(side_effect=lambda _: found.copy())),
                patch.object(self.vault, "_commit", AsyncMock(side_effect=OSError())),
            ):
                for width in (36, 32):
                    data = text_dump(self.source, self.accessory)
                    data["General"].append(labeled_record(new, bytes(width), "Paired HomeKit Accessory"))
                    flow = self.flow("reconfigure", entry)
                    await flow.async_step_devices({"devices": [new]})
                    await flow.async_step_policy({"recovery_devices": [new]})
                    result = await self.finish_flow(
                        flow, await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                    )
                    self.assertEqual(result["reason"], "verification_failed")
        backend.inspect_recovery.assert_awaited_once()
        self.assertEqual(self.vault.records(), {self.key: record})

    async def test_discovery_without_a_new_homepod_preserves_staged_export_for_retry(self):
        ready = self.target["accessory_id"]
        new = "disposable-new-homepod"
        record = deepcopy(self.record)
        record.pop("authorised_boot")
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        data = text_dump(self.source, self.accessory)
        data["General"].append(labeled_record(new, bytes(32), "Paired HomeKit Accessory"))
        unrelated = "disposable-unrelated-homepod"
        found = {identifier: {"name": identifier} for identifier in (ready, new, unrelated)}

        async with self.flow_environment() as backend:
            for phase, error in (("active", True), ("active", False), ("prepared", False)):
                record.update(phase=phase, commissioned=phase == "active", cancelled=phase == "prepared")
                await self.vault.put(self.key, record)
                first_browse = (
                    OSError() if error else {identifier: found[identifier] for identifier in (ready, unrelated)}
                )
                step = "discovery_failed" if error else "import_matches"
                discover = AsyncMock(side_effect=[first_browse, found.copy()])
                with patch.object(config_flow, "discover_devices", discover):
                    flow = self.flow("reconfigure", entry)
                    await flow.async_step_credentials()
                    result = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                    self.assertEqual(result["step_id"], step)
                    self.assertIn("devices", result["menu_options"])
                    self.assertIn("finish_import", result["menu_options"])
                    if error:
                        flow.cur_step = result
                        self.assertIs(await flow.async_step_discovery_failed(), result)
                    result = await flow.async_step_devices()
                    self.assertEqual(result["step_id"], "devices")
                    self.assertEqual(set(flow._discovered), {new})
                    self.assertIsNotNone(flow._imported)
        backend.inspect_recovery.assert_not_called()

    async def test_repeat_export_preserves_paused_setup_until_explicit_resume(self):
        identifier = self.target["accessory_id"]
        self.record["flow_id"] = "interrupted-setup"
        await self.vault.put(self.key, self.record)

        async def paste(source):
            content = json.dumps(text_dump(source, self.accessory))
            flow = self.flow()
            await flow.async_step_user()
            await flow.async_step_devices({"devices": [identifier]})
            await flow.async_step_policy({"recovery_devices": []})
            return await self.finish_flow(flow, await flow.async_step_credential_export({"credential_export": content}))

        async def rename_during_read(*args, **kwargs):
            record = self.vault.record(self.key)
            record["name"] = "Renamed HomePod"
            await self.vault.put(self.key, record)
            return {"temperature": 20, "humidity": 40}

        async with self.flow_environment() as backend:
            self.assertEqual((await paste(self.source))["reason"], "verification_failed")
            self.assertEqual(self.vault.records(), {self.key: self.record})
            await self.vault.pause_flow("interrupted-setup")
            paused = self.vault.records()
            different, _, _ = fixtures.export_fixture()
            different["iOSPairingId"] = "disposable-other-owner"
            self.assertEqual((await paste(different))["reason"], "verification_failed")
            backend.inspect_recovery.assert_not_called()

            backend.inspect_recovery.side_effect = SafetyFailure("source_not_admin")
            self.assertEqual((await paste(self.source))["reason"], "verification_failed")
            backend.inspect_recovery.assert_awaited_once()
            self.assertEqual(self.vault.records(), paused)

            backend.inspect_recovery.side_effect = None
            backend.read_ha.side_effect = rename_during_read
            self.assertEqual((await paste(self.source))["reason"], "verification_failed")
            paused[self.key]["name"] = "Renamed HomePod"
            self.assertEqual(self.vault.records(), paused)

            backend.read_ha.side_effect = None
            result = await paste(self.source)
            self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
            self.assertEqual(result["data"]["device_keys"], [self.key])
            self.assertEqual(backend.inspect_recovery.await_count, 3)
            self.assertEqual(self.vault.records(), paused)
            await self.provisioner.inspect(self.key)
            self.backend.restore_missing.assert_not_called()

    async def test_concurrent_bulk_and_manual_setup_reserve_only_one_record_per_accessory(self):
        identifier = self.target["accessory_id"]
        data = parse_export(json.dumps(text_dump(self.source, self.accessory)))
        earlier_probe = asyncio.Event()
        finish_earlier_probe = asyncio.Event()

        async def inspect(_target):
            if not earlier_probe.is_set():
                earlier_probe.set()
                await asyncio.wait_for(finish_earlier_probe.wait(), 2)
            return {"recovery_admin_verified": True}

        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = inspect
            manual, bulk = self.flow(), self.flow()
            for label, flow in (("manual", manual), ("bulk", bulk)):
                flow.flow_id = label
                await flow._access()
                flow._selected = [identifier]
                flow._recovery_ids = []
                flow._discovered = {identifier: {"name": "Disposable HomePod"}}
                flow._imported = data
            bulk._export_import = True
            pending = asyncio.create_task(manual._prepare())
            try:
                await asyncio.wait_for(earlier_probe.wait(), 2)
                keys = await bulk._prepare()
            finally:
                finish_earlier_probe.set()
                duplicate = await pending
        self.assertEqual(backend.inspect_recovery.await_count, 2)
        self.assertEqual(duplicate, [])
        self.assertEqual(list(self.vault.records()), keys)
        self.assertEqual(len(keys), 1)

    async def test_probe_deadline_skips_unreachable_homepod_without_losing_a_slow_journal_write(self):
        ready = self.target["accessory_id"]
        slow = "disposable-slow-journal"
        offline = "disposable-unreachable-homepod"
        selected = [ready, offline, slow]
        found = {identifier: {"name": identifier} for identifier in selected}
        data = text_dump(self.source, self.accessory)
        for identifier in (slow, offline):
            data["General"].append(labeled_record(identifier, bytes(32), "Paired HomeKit Accessory"))
        writing = asyncio.Event()
        release = threading.Event()
        write = vault_module._write
        probe_timeout = 0.05

        async def inspect(target):
            if target["accessory_id"] == offline:
                await asyncio.Event().wait()
            return {"recovery_admin_verified": True}

        def write_after_deadline(config_dir, data):
            if len(data["records"]) == 2:
                self.hass.loop.call_soon_threadsafe(writing.set)
                self.assertTrue(release.wait(5))
            write(config_dir, data)

        async with self.flow_environment() as backend:
            backend.inspect_recovery.side_effect = inspect
            with (
                patch.object(config_flow, "discover_devices", AsyncMock(return_value=found)),
                patch.object(provisioning, "PREPARATION_PROBE_TIMEOUT", probe_timeout),
                patch.object(vault_module, "_write", write_after_deadline),
            ):
                flow = self.flow()
                await flow.async_step_user()
                await flow.async_step_devices({"devices": selected})
                await flow.async_step_policy({"recovery_devices": []})
                result = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                try:
                    await asyncio.wait_for(writing.wait(), 5)
                    await asyncio.sleep(probe_timeout * 2)
                finally:
                    release.set()
                result = await self.finish_flow(flow, result)
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        records = self.vault.records()
        self.assertEqual(set(result["data"]["device_keys"]), set(records))
        self.assertEqual({record["target"]["accessory_id"] for record in records.values()}, {ready, slow})
        backend.restore_missing.assert_not_called()

    async def test_bulk_import_can_retry_an_existing_unverified_record_with_its_original_pin(self):
        record = deepcopy(self.record)
        record["phase"] = "needs_credentials"
        record["target"].pop("source")
        record.pop("source_pin")
        await self.vault.put(self.key, record)
        entry = fixtures.entry({"device_keys": [self.key]})
        self.hass.config_entries._entries[entry.entry_id] = entry
        identifier = self.target["accessory_id"]
        valid = text_dump(self.source, self.accessory)
        mismatch = deepcopy(valid)
        mismatch["General"][1]["v_Data"] = b64(b"0" * 64)
        # Fully finish both eager and deferred flows. This isolated fixture
        # has no HA integration loader to service the requested reload.
        async with self.flow_environment() as backend:
            reload = self.enterContext(patch.object(self.hass.config_entries, "async_schedule_reload"))
            for data, expected in ((mismatch, []), (valid, [self.key])):
                flow = self.flow("reconfigure", entry)
                await flow.async_step_devices({"devices": [identifier]})
                await flow.async_step_policy({"recovery_devices": [identifier]})
                result = await flow.async_step_credential_export({"credential_export": json.dumps(data)})
                finished = await self.finish_flow(flow, result)
                self.assertEqual(finished["type"], FlowResultType.ABORT)
                self.assertEqual(flow._task.result(), expected)
            reload.assert_called_once()
            backend.inspect_recovery.assert_awaited_once()
        self.assertEqual(self.vault.records()[self.key]["phase"], "prepared")
        self.assertEqual(self.vault.records()[self.key]["target"]["ha_id"], record["target"]["ha_id"])

    async def test_cancelled_unverified_device_requires_targeted_resume(self):
        record = deepcopy(self.record)
        record["phase"] = "needs_credentials"
        record["target"].pop("source")
        record.pop("source_pin")
        await self.vault.put(self.key, record)
        await self.vault.pause(self.key)
        saved = self.vault.records()
        entry = fixtures.entry({"device_keys": [self.key]})
        entry.runtime_data = self.loaded_runtime(entry, saved)
        self.hass.config_entries._entries[entry.entry_id] = entry
        identifier = self.target["accessory_id"]
        content = json.dumps(text_dump(self.source, self.accessory))

        async with self.flow_environment() as backend:
            flow = self.flow("reconfigure", entry)
            await flow.async_step_devices({"devices": [identifier]})
            await flow.async_step_policy({"recovery_devices": [identifier]})
            result = await self.finish_flow(
                flow, await flow.async_step_credential_export({"credential_export": content})
            )
            self.assertEqual(result["reason"], "verification_failed")
            self.assertEqual(self.vault.records(), saved)
            backend.inspect_recovery.assert_not_called()

            resume = self.flow("reconfigure", entry)
            await resume.async_step_manage({"device": self.key})
            result = await resume.async_step_manage_resume({})
            self.assertEqual(result["step_id"], "credentials")
            result = await self.finish_flow(
                resume, await resume.async_step_credential_export({"credential_export": content})
            )
            self.assertEqual(result["reason"], "reconfigure_successful")
            self.assertEqual(await resume._task, [self.key])
            entry.runtime_data.accept_inventory.assert_awaited_once()
            backend.inspect_recovery.assert_awaited_once()
        resumed = self.vault.record(self.key)
        self.assertEqual(resumed["phase"], "prepared")
        self.assertFalse(resumed["cancelled"])
