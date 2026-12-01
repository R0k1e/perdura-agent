"""Object-rule ancestry is no longer the permission authority.

The tests that lived here asserted that an ancestor none survives a
descendant allow, that an unmatched object is missing authority, and that
permissions off asks nothing and refuses only an outside write. Those
controls are removed. A stored rule does not allow or deny. An outside
write asks when the approval policy is on-request. The sandbox mode,
approval policy, protected paths and startup migration are
test_sandbox_approval.py.
"""

import perdura.abi.plugin.permission as permission


def test_permissions_mode_is_not_a_public_control() -> None:
    assert not hasattr(permission, "PermissionsMode")
