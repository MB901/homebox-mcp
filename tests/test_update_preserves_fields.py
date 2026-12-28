"""Updates must not lose the fields the caller did not ask to change.

Homebox's PUT endpoints replace the whole record: a field missing from the
payload is reset to its zero value. The fake servers below reproduce that, so
a field forgotten by the client shows up as lost data.

Run with: python -m unittest discover -s tests
"""

import copy
import json
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "homebox-mcp" / "app"))

from config import Config  # noqa: E402
from homebox_client import HomeboxClient  # noqa: E402

LOCATION_TYPE = {"id": "type-location", "name": "Location", "isLocation": True}
ITEM_TYPE = {"id": "type-item", "name": "Item", "isLocation": False}

# What Homebox v0.27.1 stores when a field is missing from the payload
# (`EntityUpdate` in backend/internal/data/repo/repo_entities.go).
ENTITY_ZERO_VALUES = {
    "name": "",
    "description": "",
    "quantity": 0,
    "assetId": "",
    "insured": False,
    "archived": False,
    "serialNumber": "",
    "modelNumber": "",
    "manufacturer": "",
    "lifetimeWarranty": False,
    "warrantyExpires": "",
    "warrantyDetails": "",
    "purchasePrice": 0,
    "purchaseDate": "",
    "purchaseFrom": "",
    "soldDate": "",
    "soldTo": "",
    "soldPrice": 0,
    "soldNotes": "",
    "notes": "",
    "fields": [],
    "syncChildEntityLocations": False,
}

# `ItemUpdate` in Homebox v0.24.2.
LEGACY_ITEM_ZERO_VALUES = {
    key: value
    for key, value in ENTITY_ZERO_VALUES.items()
    if key not in ("purchaseDate", "soldDate", "syncChildEntityLocations")
} | {"purchaseTime": "", "soldTime": "", "syncChildItemsLocations": False}

FILLED_VALUES = {
    "name": "Vis",
    "description": "Boîte de vis",
    "quantity": 2.5,
    "assetId": "000-205",
    "insured": True,
    "archived": True,
    "serialNumber": "SN-1",
    "modelNumber": "M-1",
    "manufacturer": "ACME",
    "lifetimeWarranty": True,
    "warrantyExpires": "2030-01-02",
    "warrantyDetails": "Sur facture",
    "purchasePrice": 12.5,
    "purchaseDate": "2026-01-02",
    "purchaseFrom": "Lidl",
    "soldDate": "2026-03-04",
    "soldTo": "Bob",
    "soldPrice": 5,
    "soldNotes": "Remis en main propre",
    "notes": "À trier",
    "fields": [
        {
            "id": "field-1",
            "type": "text",
            "name": "Taille",
            "textValue": "4x40",
            "numberValue": 0,
            "booleanValue": False,
        }
    ],
    "syncChildEntityLocations": True,
}


def entity(entity_id, entity_type, **overrides):
    return {
        "id": entity_id,
        **copy.deepcopy(FILLED_VALUES),
        "entityType": entity_type,
        "parent": {"id": "loc-parent", "name": "Cave"},
        "tags": [{"id": "tag-1", "name": "à vérifier"}],
        **overrides,
    }


class FakeHomebox:
    """In-memory Homebox whose PUT endpoints replace the whole record."""

    def __init__(self, legacy=False):
        self.legacy = legacy
        self.records = {}
        self.payload = None

    def add(self, path, record):
        self.records[path] = record

    def client(self):
        client = HomeboxClient(
            Config(
                homebox_url="http://homebox.test",
                homebox_token="test",
                mcp_auth_enabled=False,
                mcp_auth_token="",
            )
        )
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        return client

    def handle(self, request):
        path = request.url.path.removeprefix("/api/v1")
        if path == "/entities":
            return httpx.Response(404) if self.legacy else httpx.Response(200, json={"items": []})
        if path not in self.records:
            return httpx.Response(404)
        if request.method == "PUT":
            self.payload = json.loads(request.content)
            self.records[path] = self.replace(path, self.records[path], self.payload)
        return httpx.Response(200, json=self.records[path])

    @staticmethod
    def replace(path, old, payload):
        def ref(key):
            return {"id": payload[key]} if payload.get(key) else None

        if path.startswith("/tags/"):
            return {
                "id": old["id"],
                "parentId": payload.get("parentId"),
                **{key: payload.get(key, "") for key in ("name", "description", "color", "icon")},
            }
        if path.startswith("/locations/"):
            return {
                "id": old["id"],
                "name": payload.get("name", ""),
                "description": payload.get("description", ""),
                "parent": ref("parentId"),
            }

        legacy = path.startswith("/items/")
        zero_values = LEGACY_ITEM_ZERO_VALUES if legacy else ENTITY_ZERO_VALUES
        new = {key: payload.get(key, zero) for key, zero in zero_values.items()}
        new["id"] = old["id"]
        new["parent"] = ref("parentId")
        if legacy:
            new["location"] = ref("locationId")
            labels = "tags" if "tags" in old else "labels"
            new[labels] = [{"id": i} for i in payload.get(labels[:-1] + "Ids") or []]
        else:
            new["tags"] = [{"id": i} for i in payload.get("tagIds") or []]
            new["entityType"] = ref("entityTypeId") or old["entityType"]
            if payload.get("locationId"):
                new["locationId"] = payload["locationId"]
        return new


def comparable(record):
    """Reduce linked records to their id: only the link itself matters here."""
    result = {}
    for key, value in record.items():
        if key in ("parent", "location", "entityType"):
            value = value["id"] if value else None
        elif key in ("tags", "labels"):
            value = [link["id"] for link in value]
        result[key] = value
    return result


class UpdateTestCase(unittest.IsolatedAsyncioTestCase):
    legacy = False

    def setUp(self):
        self.homebox = FakeHomebox(legacy=self.legacy)
        self.client = self.homebox.client()
        self.addAsyncCleanup(self.client.close)

    async def assert_only_changes(self, path, call, **expected):
        """Run an update and check that nothing but `expected` has changed."""
        before = comparable(self.homebox.records[path])
        await call
        self.assertEqual(comparable(self.homebox.records[path]), {**before, **expected})


class UpdateLocationTest(UpdateTestCase):
    path = "/entities/loc-1"

    def setUp(self):
        super().setUp()
        self.homebox.add(self.path, entity("loc-1", LOCATION_TYPE))

    async def test_description_and_parent(self):
        """The call that wiped the asset ID of a real location."""
        await self.assert_only_changes(
            self.path,
            self.client.update_location("loc-1", description="Vis métal", parent_id="loc-2"),
            description="Vis métal",
            parent="loc-2",
        )

    async def test_name_only(self):
        await self.assert_only_changes(
            self.path, self.client.update_location("loc-1", name="Mallette"), name="Mallette"
        )

    async def test_empty_parent_clears_it(self):
        await self.assert_only_changes(
            self.path, self.client.update_location("loc-1", parent_id=""), parent=None
        )

    async def test_missing_asset_id_is_not_sent(self):
        """Sent as "", it would be stored as -1 and never be numbered again."""
        self.homebox.records[self.path]["assetId"] = ""
        await self.client.update_location("loc-1", name="Mallette")
        self.assertNotIn("assetId", self.homebox.payload)


class UpdateItemTest(UpdateTestCase):
    path = "/entities/item-1"

    def setUp(self):
        super().setUp()
        self.homebox.add(self.path, entity("item-1", ITEM_TYPE))

    async def test_quantity_only(self):
        await self.assert_only_changes(
            self.path, self.client.update_item("item-1", quantity=0), quantity=0
        )

    async def test_every_field_can_be_changed(self):
        await self.assert_only_changes(
            self.path,
            self.client.update_item(
                "item-1",
                name="Clous",
                insured=False,
                asset_id="000-300",
                serial_number="",
                purchase_date="2026-05-06",
                labels=[],
                notes="Trié",
            ),
            name="Clous",
            insured=False,
            assetId="000-300",
            serialNumber="",
            purchaseDate="2026-05-06T00:00:00.000Z",
            tags=[],
            notes="Trié",
        )

    async def test_move(self):
        await self.assert_only_changes(
            self.path, self.client.move_item("item-1", "loc-2"), parent="loc-2"
        )

    async def test_own_location_is_kept(self):
        self.homebox.add(self.path, entity("item-1", ITEM_TYPE, locationId="loc-9"))
        await self.assert_only_changes(
            self.path, self.client.update_item("item-1", notes="Trié"), notes="Trié"
        )

    async def test_own_location_is_kept_when_parent_is_unchanged(self):
        self.homebox.add(self.path, entity("item-1", ITEM_TYPE, locationId="loc-9"))
        await self.assert_only_changes(self.path, self.client.move_item("item-1", "loc-parent"))

    async def test_own_location_is_dropped_on_move(self):
        """Homebox rejects a locationId that differs from a parent location."""
        self.homebox.add(self.path, entity("item-1", ITEM_TYPE, locationId="loc-9"))
        await self.client.move_item("item-1", "loc-2")
        self.assertNotIn("locationId", self.homebox.payload)


class UpdateLabelTest(UpdateTestCase):
    async def test_color_only(self):
        path = "/tags/tag-1"
        self.homebox.add(
            path,
            {
                "id": "tag-1",
                "name": "Vis",
                "description": "Visserie",
                "color": "#ff0000",
                "icon": "mdi-screw",
                "parentId": "tag-0",
            },
        )
        await self.assert_only_changes(
            path, self.client.update_label("tag-1", color="#00ff00"), color="#00ff00"
        )


class LegacyUpdateTest(UpdateTestCase):
    legacy = True

    def add_item(self, labels_key):
        item = {
            "id": "item-1",
            **{k: v for k, v in FILLED_VALUES.items() if k in LEGACY_ITEM_ZERO_VALUES},
            "purchaseTime": "2026-01-02",
            "soldTime": "2026-03-04",
            "syncChildItemsLocations": True,
            "location": {"id": "loc-1"},
            "parent": {"id": "item-0"},
            labels_key: [{"id": "label-1"}],
        }
        self.homebox.add("/items/item-1", item)

    async def test_item(self):
        for labels_key in ("labels", "tags"):
            with self.subTest(labels_key):
                self.add_item(labels_key)
                await self.assert_only_changes(
                    "/items/item-1", self.client.update_item("item-1", notes="Trié"), notes="Trié"
                )

    async def test_location(self):
        self.homebox.add(
            "/locations/loc-1",
            {"id": "loc-1", "name": "Cave", "description": "Sous-sol", "parent": {"id": "loc-0"}},
        )
        await self.assert_only_changes(
            "/locations/loc-1", self.client.update_location("loc-1", name="Cellier"), name="Cellier"
        )


if __name__ == "__main__":
    unittest.main()
