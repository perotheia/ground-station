"""The security vault's signer: the one program of the ground station that opens a fleet's private key.

Security model, section 3 (rules A1 to A9). Nothing outside this package reads the vault's folder; the API,
the page, colony's controller and the tools ask the signer, and the signer decides by what the caller proves.
"""
