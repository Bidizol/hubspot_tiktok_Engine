#!/usr/bin/env python3
"""Idempotent HubSpot deal-property provisioning for a connected portal.

Call this after OAuth authorization, using an access token belonging to the
portal being provisioned. This module does not obtain tokens, persist portal
state, or alter existing properties. It only creates missing properties and
verifies that existing definitions are compatible with the deal worker.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


HUBSPOT_PROPERTIES_URL = "https://api.hubapi.com/crm/properties/2026-09/deals"


@dataclass(frozen=True)
class RequiredDealProperty:
    name: str
    label: str
    description: str
    has_unique_value: bool


REQUIRED_DEAL_PROPERTIES = (
    RequiredDealProperty(
        name="tiktok_lead_external_id",
        label="TikTok lead external ID",
        description=(
            "Stable external identifier for a TikTok Comment Monitor lead. "
            "Used to reconcile HubSpot deals with the source lead."
        ),
        has_unique_value=False,
    ),
    RequiredDealProperty(
        name="tiktok_lead_external_id_unique",
        label="TikTok Lead External ID (Unique)",
        description=(
            "Unique stable identifier for a TikTok Comment Monitor lead. "
            "HubSpot enforces uniqueness to prevent duplicate deals."
        ),
        has_unique_value=True,
    ),
)


class PortalProvisioningError(RuntimeError):
    """Raised when a portal cannot be safely provisioned."""


class HubSpotDealPropertyProvisioner:
    """Create missing required deal properties and verify their definitions."""

    def __init__(
        self,
        http_client: Any | None = None,
        *,
        base_url: str = HUBSPOT_PROPERTIES_URL,
    ):
        self.http = http_client or httpx.Client(timeout=30.0)
        self._owns_http = http_client is None
        self.base_url = base_url.rstrip("/")

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    @staticmethod
    def _headers(access_token: str) -> dict[str, str]:
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError("A valid HubSpot access token is required")
        return {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _read_property(response: httpx.Response, property_name: str) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise PortalProvisioningError(
                f"HubSpot returned non-JSON property data for {property_name}"
            ) from exc
        if not isinstance(data, dict):
            raise PortalProvisioningError(
                f"HubSpot returned an invalid property definition for {property_name}"
            )
        return data

    def _get_property(
        self, access_token: str, property_name: str
    ) -> httpx.Response:
        return self.http.get(
            f"{self.base_url}/{property_name}",
            headers=self._headers(access_token),
            timeout=30.0,
        )

    def _verify(
        self, definition: dict[str, Any], required: RequiredDealProperty
    ) -> dict[str, Any]:
        expected = {
            "type": "string",
            "fieldType": "text",
            "hasUniqueValue": required.has_unique_value,
        }
        mismatches = {
            key: {"expected": value, "actual": definition.get(key)}
            for key, value in expected.items()
            if definition.get(key) != value
        }
        if definition.get("archived") is True:
            mismatches["archived"] = {"expected": False, "actual": True}
        if mismatches:
            raise PortalProvisioningError(
                f"Existing HubSpot deal property {required.name} is incompatible: "
                f"{mismatches}. It was not modified."
            )
        return {
            "name": required.name,
            "status": "verified",
            "hasUniqueValue": required.has_unique_value,
        }

    def ensure_property(
        self, access_token: str, required: RequiredDealProperty
    ) -> dict[str, Any]:
        response = self._get_property(access_token, required.name)

        if response.status_code == 200:
            return self._verify(
                self._read_property(response, required.name), required
            )

        if response.status_code != 404:
            self._raise_api_error("read", required.name, response)

        payload = {
            "name": required.name,
            "label": required.label,
            "description": required.description,
            "groupName": "dealinformation",
            "type": "string",
            "fieldType": "text",
            "hasUniqueValue": required.has_unique_value,
        }
        created = self.http.post(
            self.base_url,
            headers=self._headers(access_token),
            json=payload,
            timeout=30.0,
        )

        if created.status_code == 409:
            # Another onboarding attempt may have created the property after
            # our initial GET. Re-read and verify; never assume it is compatible.
            response = self._get_property(access_token, required.name)
            if response.status_code != 200:
                self._raise_api_error("verify after concurrent create", required.name, response)
            return self._verify(
                self._read_property(response, required.name), required
            )

        if created.status_code not in (200, 201):
            self._raise_api_error("create", required.name, created)

        definition = self._read_property(created, required.name)
        result = self._verify(definition, required)
        result["status"] = "created_and_verified"
        return result

    @staticmethod
    def _raise_api_error(
        operation: str, property_name: str, response: httpx.Response
    ) -> None:
        try:
            detail = response.text[:1500]
        except Exception:
            detail = ""
        raise PortalProvisioningError(
            f"HubSpot property {operation} failed for {property_name} "
            f"(HTTP {response.status_code}): {detail}"
        )

    def provision(self, portal_id: str, access_token: str) -> dict[str, Any]:
        """Ensure all worker-required properties exist and match their contract."""
        if not str(portal_id).strip():
            raise ValueError("portal_id is required")
        results = [
            self.ensure_property(access_token, required)
            for required in REQUIRED_DEAL_PROPERTIES
        ]
        return {
            "portal_id": str(portal_id),
            "status": "ready",
            "properties": results,
        }


def provision_hubspot_deal_properties(
    portal_id: str,
    access_token: str,
    *,
    http_client: Any | None = None,
) -> dict[str, Any]:
    """Convenience entry point for the OAuth onboarding callback."""
    provisioner = HubSpotDealPropertyProvisioner(http_client=http_client)
    try:
        return provisioner.provision(portal_id, access_token)
    finally:
        provisioner.close()
