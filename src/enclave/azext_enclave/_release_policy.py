# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Build an Azure Key Vault secure key release policy template for an SNP enclave image."""


def release_policy(measurement: str) -> dict:
    """Release only to a non-debug, non-migratable SNP enclave at VMPL 0 with this launch measurement.

    The key owner replaces the <MAA_URL> authority with their attestation provider URL before applying it.
    """
    claims = [
        ('x-ms-attestation-type', 'sevsnpvm'),
        ('x-ms-sevsnpvm-is-debuggable', False),
        ('x-ms-sevsnpvm-migration-allowed', False),
        ('x-ms-sevsnpvm-vmpl', 0),
        # Attestation tokens report the measurement in lowercase hex.
        ('x-ms-sevsnpvm-launchmeasurement', measurement.lower()),
    ]
    return {'version': '1.0.0', 'anyOf': [{
        'authority': '<MAA_URL>',
        'allOf': [{'claim': claim, 'equals': value} for claim, value in claims],
    }]}
