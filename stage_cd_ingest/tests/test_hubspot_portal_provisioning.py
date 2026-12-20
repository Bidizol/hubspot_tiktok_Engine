import unittest

import httpx

from stage_cd_ingest.hubspot_portal_provisioning import (
    HubSpotDealPropertyProvisioner,
    PortalProvisioningError,
    REQUIRED_DEAL_PROPERTIES,
)


def property_definition(required):
    return {
        "name": required.name,
        "label": required.label,
        "type": "string",
        "fieldType": "text",
        "hasUniqueValue": required.has_unique_value,
        "hidden": False,
        "archived": False,
    }


class FakeHTTP:
    def __init__(self, get_responses=None, post_responses=None):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.get_calls = []
        self.post_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self.get_responses.pop(0)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self.post_responses.pop(0)


def response(status, data=None, text=None):
    return httpx.Response(
        status,
        json=data if data is not None else None,
        text=text,
        request=httpx.Request("GET" if status == 200 else "POST", "https://api.hubapi.com/test"),
    )


class HubSpotDealPropertyProvisioningTests(unittest.TestCase):
    def test_creates_missing_properties_with_expected_unique_flags(self):
        required = REQUIRED_DEAL_PROPERTIES[0]
        unique = REQUIRED_DEAL_PROPERTIES[1]
        http = FakeHTTP(
            get_responses=[response(404), response(404)],
            post_responses=[
                response(201, property_definition(required)),
                response(201, property_definition(unique)),
            ],
        )
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        result = provisioner.provision("147711281", "access-token")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(
            [item["status"] for item in result["properties"]],
            ["created_and_verified", "created_and_verified"],
        )
        payloads = [call[1]["json"] for call in http.post_calls]
        self.assertEqual(
            [payload["hasUniqueValue"] for payload in payloads],
            [False, True],
        )
        self.assertTrue(all(payload["type"] == "string" for payload in payloads))
        self.assertTrue(all(payload["fieldType"] == "text" for payload in payloads))
        self.assertTrue(all(payload["groupName"] == "dealinformation" for payload in payloads))

    def test_existing_compatible_properties_are_left_unchanged(self):
        definitions = [
            property_definition(required)
            for required in REQUIRED_DEAL_PROPERTIES
        ]
        http = FakeHTTP(get_responses=[response(200, item) for item in definitions])
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        result = provisioner.provision("147632266", "access-token")

        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(http.post_calls), 0)
        self.assertEqual(
            [item["status"] for item in result["properties"]],
            ["verified", "verified"],
        )

    def test_incompatible_existing_unique_property_is_not_overwritten(self):
        first, unique = REQUIRED_DEAL_PROPERTIES
        incompatible = property_definition(unique)
        incompatible["hasUniqueValue"] = False
        http = FakeHTTP(
            get_responses=[
                response(200, property_definition(first)),
                response(200, incompatible),
            ]
        )
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        with self.assertRaisesRegex(PortalProvisioningError, "incompatible"):
            provisioner.provision("147711281", "access-token")

        self.assertEqual(len(http.post_calls), 0)

    def test_non_404_read_error_stops_without_creating(self):
        http = FakeHTTP(get_responses=[response(403, {"message": "missing scope"})])
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        with self.assertRaisesRegex(PortalProvisioningError, "HTTP 403"):
            provisioner.ensure_property("access-token", REQUIRED_DEAL_PROPERTIES[0])

        self.assertEqual(len(http.post_calls), 0)

    def test_concurrent_creation_is_re_read_and_verified(self):
        required = REQUIRED_DEAL_PROPERTIES[0]
        http = FakeHTTP(
            get_responses=[
                response(404),
                response(200, property_definition(required)),
            ],
            post_responses=[response(409, {"message": "already exists"})],
        )
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        result = provisioner.ensure_property("access-token", required)

        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(http.post_calls), 1)
        self.assertEqual(len(http.get_calls), 2)

    def test_missing_access_token_is_rejected_before_api_call(self):
        http = FakeHTTP()
        provisioner = HubSpotDealPropertyProvisioner(http_client=http)

        with self.assertRaises(ValueError):
            provisioner.provision("147711281", "")

        self.assertEqual(http.get_calls, [])
        self.assertEqual(http.post_calls, [])


if __name__ == "__main__":
    unittest.main()
