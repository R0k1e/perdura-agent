"""The reviewed native Context format's partition and core Message shapes.

Keyed uniformly by `ActorStatePartition | MessageName` (message-log-payload-
migration-authority): a persisted Actor-state partition and a persisted core
`MessageDefinition` payload are the same kind of claim -- a reviewed digest of
the shape currently written -- so they share one table instead of two parallel
ones, and the walk covers core Message payloads as well as partitions.

These declarations describe the fresh Context/Run format. They do not admit
retired Job stores or supply a migration reader for their payloads.
The code-has-one-of-each decision requires explicit event origin, current
observation pages, complete prompt capture, measured execution and current
approval and compaction facts in that same fresh format.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from pydantic import BaseModel, ConfigDict, Field


class PersistedStructure(BaseModel):
    """One reviewed claim about a partition or Message payload's current shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


PERSISTED_STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_MAINTAINED_HISTORY: PersistedStructure(
        digest="734d77f5af24c48131d48dbdd1c1735b2f69af67f074fdf9275c26357b5e0e43"  # pragma: allowlist secret
    ),
    MessageName("context.maintenance.history_committed"): PersistedStructure(
        digest="734d77f5af24c48131d48dbdd1c1735b2f69af67f074fdf9275c26357b5e0e43"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_CODE_GOAL_REVISION: PersistedStructure(
        digest="ee37472e22b01ae92ba8bb3932978bbf05ebb7c2cedd004bf65ac00f87fc034d"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_CODE_RUN_ACTIVE: PersistedStructure(
        digest="e908894b18fccbd51ef4cfb3af0f76073132c1c45c23e429baa3165424b552ae"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_CODE_RUN_PENDING: PersistedStructure(
        digest="516a8dcf92c65eef98e034b99bbd883e56ca442d6289fb520f6d41f46cb3e561"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_CODE_RUN_SETTLED: PersistedStructure(
        digest="691f7c8a6d68336d87fcee4695720689e3cc02f39becd1efe788c8ce3fb30331"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_INFERENCE_NOTE: PersistedStructure(
        digest="3b6c403807007cd880971f0d27729349c86af9ebffa7833aba18b9f4805bbbc5"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_NAMESPACE_VIEW: PersistedStructure(
        digest="d847ad693e81bf2d8a3bdc9761be25a435660d9a9e2da095ed7f5f3f60d52baf"  # pragma: allowlist secret
    ),
    MessageName("code_run.namespace_observed"): PersistedStructure(
        digest="d847ad693e81bf2d8a3bdc9761be25a435660d9a9e2da095ed7f5f3f60d52baf"  # pragma: allowlist secret
    ),
    MessageName("code_run.submitted"): PersistedStructure(
        digest="29a7fe39ad5107fb5ab6d1cd5c1c530e01b70170e2be6489a1b94f3090a9928d"  # pragma: allowlist secret
    ),
    MessageName("code_run.claimed"): PersistedStructure(
        digest="e908894b18fccbd51ef4cfb3af0f76073132c1c45c23e429baa3165424b552ae"  # pragma: allowlist secret
    ),
    MessageName("code_run.released"): PersistedStructure(
        digest="e9a82a528463df5e48c2abd2039ca2d434380b633172fbcb6b60325c6bb9cf76"  # pragma: allowlist secret
    ),
    MessageName("code_run.cancel_requested"): PersistedStructure(
        digest="eba68fceb40c13c56c770aacfd7c1f1ccdbba43e09f4c04ab56562c6e4a9e3b7"  # pragma: allowlist secret
    ),
    MessageName("code_run.still_running"): PersistedStructure(
        digest="09b5a995db75e5f8aea2dbd7a631558647f7e32605f009970a1ffc122153fb70"  # pragma: allowlist secret
    ),
    MessageName("code_run.settled"): PersistedStructure(
        digest="691f7c8a6d68336d87fcee4695720689e3cc02f39becd1efe788c8ce3fb30331"  # pragma: allowlist secret
    ),
    MessageName("inference.reply_recorded"): PersistedStructure(
        digest="544de6f55760fa2e9095c4f8c176f0b07b61aeadc6065e6bd695ecf45ea0e828"  # pragma: allowlist secret
    ),
    MessageName("workspace.handoff"): PersistedStructure(
        digest="9aea765403a5567ca69216e68219db10e7882fcea3c823e303c7b713d86d2568"  # pragma: allowlist secret
    ),
    MessageName("result.version_published"): PersistedStructure(
        digest="572af82f8dad9d0724f63acec7d4ece0aa4c9e8fd270306fe5d661b9da064c7e"  # pragma: allowlist secret
    ),
    MessageName("instance.dashboard_seen_recorded"): PersistedStructure(
        digest="e1a9c321227dac163ec339d402bf43ed083ee5685ad86cd59abeb7d70ebf413f"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_RESULT_STORE: PersistedStructure(
        digest="3de8e1e03189342366be7d035824294b3c3e9b7fbc7a1e82d45dcd9ac85da3fe"  # pragma: allowlist secret
    ),
    ActorStatePartition.INSTANCE_DASHBOARD_SEEN: PersistedStructure(
        digest="15e5f92be320c6e393a26e1e39b6d8e9c9fc6e5e8030e6b275fcbdb34286ea16"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_COMMUNICATION_CHANNEL: PersistedStructure(
        digest="5c7c95bab7ff720b2a162cdaa241ceac58dadeea242cd81949962adb7f85afbd"
    ),
    ActorStatePartition.CONTEXT_COMMUNICATION_ENDPOINT: PersistedStructure(
        digest="3b81b0965eac4c479c819486f0e4ca451289dbb051c3397e4ca505217a85a6f1"
    ),
    ActorStatePartition.CONTEXT_COMMUNICATION_MEMBERSHIP: PersistedStructure(
        digest="c5bf3a0617f250aac93d6ab73b4efbc85f21af288f19d7e2e0ebc3e257456565"
    ),
    ActorStatePartition.CONTEXT_COMMUNICATION_MESSAGE: PersistedStructure(
        digest="cbdad04b245abdc405b3962f2c10b5d632f240e2d0024f7e77cf8a5012155f85"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_COMMUNICATION_READ_CURSOR: PersistedStructure(
        digest="830472ac14885728276f5aeff46e06b568daa00c0a8da71aa91e1e586585bc4a"
    ),
    ActorStatePartition.CONTEXT_CONVERSATION: PersistedStructure(
        digest="e74bafea58275046f647430ed26b3f6cf61761a8b7c63562243530d5e267ff6a"
    ),
    ActorStatePartition.CONTEXT_CONVERSATION_INPUT: PersistedStructure(
        digest="b5ce5febf6ed6de1e4092bc317cc9963e121cccd550f70ae6600ac87b2cbf577"
    ),
    ActorStatePartition.CONTEXT_DEFINITION_PIN: PersistedStructure(
        digest="f780acb6a865451f1e1f16d50cd9ffc6e7abfb5f3a477e270e25b59bef35dd09"
    ),
    ActorStatePartition.CONTEXT_DELIVERY: PersistedStructure(
        digest="069e11e0b9bf46abfc15ccc47cff6680e7eb98d1e9cd30b6f72a189ec7952858"
    ),
    ActorStatePartition.CONTEXT_DELIVERY_CIRCUIT: PersistedStructure(
        digest="5857ef1142c9a725b2ae3b49e742dc5b801976e1542c2eb76d9d81405799df6d"
    ),
    ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION: PersistedStructure(
        digest="237ba0d942e65fd41fc55a8fbfbe2744c2f85d17ecf983a862f13f53f3204eb3"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_RUN: PersistedStructure(
        digest="6ee7a731e25776d7d24f9d6c0cffca4a4f55d02d2f9b30c27db402e2d59b2461"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_PERMISSION_RULE: PersistedStructure(
        digest="58bbe8c40a107903634af22391197d03bf50acbb68bd7ae54c64ac86b42035ba"
    ),
    ActorStatePartition.CONTEXT_METADATA: PersistedStructure(
        digest="9a37a4cb5fcbe6f092a5a293c4c8b22c33c6d1ee8939a658936709e07d7fe7ae"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_NAMESPACE_HEAD: PersistedStructure(
        digest="88b1e7ce35d982637b1fa154a506c7d2585c0361043b3262be916be73c485fa8"
    ),
    ActorStatePartition.CONTEXT_HISTORY_BLOB: PersistedStructure(
        digest="84c4eedaa164334bd57917b0e28f7dfe9c696407df8e5986eacb3de44d84feb2"
    ),
    ActorStatePartition.CONTEXT_OPERATION: PersistedStructure(
        digest="3494f5d3f384cf8e4e063bf087fdf2dc1d9d9b962ec2c983ab93002816291142"
    ),
    ActorStatePartition.CONTEXT_CURRENT_OPERATION: PersistedStructure(
        digest="3494f5d3f384cf8e4e063bf087fdf2dc1d9d9b962ec2c983ab93002816291142"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_PLUGIN_BINDING: PersistedStructure(
        digest="29e10ef37f96b3042df3172eb91f46312ea4c93185601cbfd1ba5417315b325e"
    ),
    ActorStatePartition.CONTEXT_PLUGIN_CONFIGURATION: PersistedStructure(
        digest="ede65d55dbe5e7ce20f0d3eb1e547134f4ee28faaae18b7c78cc14dc64b32a23"
    ),
    ActorStatePartition.CONTEXT_PLUGIN_DISABLEMENT: PersistedStructure(
        digest="07b91c182c1eb8a91c5c96c997caa4aa9d31318532e4f51b7217c30b802f94bb"
    ),
    ActorStatePartition.CONTEXT_PROMPT_DEFINITION: PersistedStructure(
        digest="6c48cf8a71011026336b0f693c77eb6e20448b5ba3d96e0c49767a62f145f24f"
    ),
    ActorStatePartition.CONTEXT_REFERENCE: PersistedStructure(
        digest="8f9955b97c75c23c3915a0c11a1db99a82001ccc4f4c102b211393cdcc566c7b"
    ),
    ActorStatePartition.CONTEXT_RESOURCE: PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    ActorStatePartition.CONTEXT_RESOURCE_EXPORT: PersistedStructure(
        digest="d4253fa7d604e84e0bf76b71db12e14f972dd8373724ad99b3a50a81fa5f6688"
    ),
    ActorStatePartition.CONTEXT_RESOURCE_GRANT: PersistedStructure(
        digest="cfdb6316d24590c080ec5a86ce562a7b49cf7854da38b850d356f656259b19c1"
    ),
    ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY: PersistedStructure(
        digest="33540c3c93fcf7400adfa0009e4f37c549fe25f9fa873a6a755a87e403f73274"
    ),
    ActorStatePartition.CONTEXT_RUN_INBOX_FRAME: PersistedStructure(
        digest="b2fdeea8eae4f8963edc060afdb0ef92c9252c25923e1d5dd9d045e1d9ca39a2"
    ),
    ActorStatePartition.CONTEXT_RUN_NAME: PersistedStructure(
        digest="3fe86eef004e722a82af125333d8b5029e125fc856a28b471c5dfca5fbb4c760"
    ),
    ActorStatePartition.CONTEXT_SCHEDULE: PersistedStructure(
        digest="7f2216ed113a66bce9bfcaf288977d7c87361e6e570cbb91ad1af6214a392d58"
    ),
    ActorStatePartition.CONTEXT_SECRET_BINDING: PersistedStructure(
        digest="1adc0b53545b3b4c6b6d73f8d25796291c07977e28c3bb1b45a265f64d6216a7"
    ),
    ActorStatePartition.CONTEXT_SECRET_DISABLEMENT: PersistedStructure(
        digest="edd9581cb05e7fa4e3fea3231f17901c1094f1997c359e35baaf5eaf8a138449"
    ),
    ActorStatePartition.CONTEXT_SETTINGS: PersistedStructure(
        digest="3921b450c83bfd57582fb84e4e0cf4dc6a58880f67950621d82d8b140829d392"
    ),
    ActorStatePartition.CONTEXT_STEP: PersistedStructure(
        digest="7ecfb7963ea7a66319ab6a75f17989c50c5b88f5adb4515b9348de0be86f1f64"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_CURRENT_STEP: PersistedStructure(
        digest="277e326af10dbc1d9b32f4743be85878be933ef2630fad28621ec263c5312f7d"  # pragma: allowlist secret
    ),
    ActorStatePartition.CONTEXT_STEP_PROMPT: PersistedStructure(
        digest="651a62c4559bcf0c8d2d48b4c2c26c4beebbaf91cbeaf5be02e99fe6f14acaf5"
    ),
    ActorStatePartition.CONTEXT_WORK_ITEM: PersistedStructure(
        digest="5df0afc12d13403ce3d9fc54d5d486940ca0a1765868a1de3ba7ae56bf6edd1b"
    ),
    ActorStatePartition.INSTANCE_CONTEXT_PROVISIONING: PersistedStructure(
        digest="2272763e1f5c005aa34ed9ffe26acc61e9aefd2bc7b54236409a7d498547f621"
    ),
    ActorStatePartition.INSTANCE_CONTEXT_ROOT: PersistedStructure(
        digest="fadd8d2f78777a7adc8b3ccef6c07b0d2d3b23259c240d60dd5ed2b6b78d6380"
    ),
    ActorStatePartition.INSTANCE_EMAIL_BINDING: PersistedStructure(
        digest="831ecdeae2b402a64e7ce3f9c87cb88a12f6affcdfaf51d275c6ac7aaf85bb6e"
    ),
    ActorStatePartition.INSTANCE_EMAIL_CONNECTION: PersistedStructure(
        digest="e9d67403e392ec3f64c9c14a6e33577a7e20d080eefa985dd633ba46ffb0069c"
    ),
    ActorStatePartition.INSTANCE_IM_DISCOVERY: PersistedStructure(
        digest="8aae8c849142c031e37f80ca9b8cd3b7034e80a68c0f74f00e7d5b69f3c76f4f"
    ),
    ActorStatePartition.INSTANCE_GATEWAY_PROFILE: PersistedStructure(
        digest="b9220e2a8ee0db0190a10f85d01d95d14af38c5be72ecf79cba2b745b7fdc1d8"
    ),
    ActorStatePartition.INSTANCE_GATEWAY_RUNTIME_FAILURE: PersistedStructure(
        digest="eaf1e82214ce97501fdb9f924416dba7ba7f825a76ef675c67d353c6639c22a5"
    ),
    ActorStatePartition.INSTANCE_GATEWAY_RUNTIME_READY: PersistedStructure(
        digest="343382297c512f8a9e4e278daf5551ebc5857b72fc6f9f9b83afa3181889c925"
    ),
    ActorStatePartition.INSTANCE_GATEWAY_SESSION: PersistedStructure(
        digest="ea4500c9527268d12323ae8b062102ae3f0e60e4dd9e0b5cdfd3599fca4d21e6"
    ),
    ActorStatePartition.INSTANCE_PLUGIN_ACTIVATION: PersistedStructure(
        digest="eaacd3942d61a856f85eaf44bd9408154b199b8a450ccbffc32a1790dea21695"
    ),
    ActorStatePartition.INSTANCE_PLUGIN_BINDING: PersistedStructure(
        digest="29e10ef37f96b3042df3172eb91f46312ea4c93185601cbfd1ba5417315b325e"
    ),
    ActorStatePartition.INSTANCE_PLUGIN_CONFIGURATION: PersistedStructure(
        digest="ede65d55dbe5e7ce20f0d3eb1e547134f4ee28faaae18b7c78cc14dc64b32a23"
    ),
    ActorStatePartition.INSTANCE_PLUGIN_PACKAGE: PersistedStructure(
        digest="1e229149d02483e1c18ff0f5283261d88734113c4e2b7afe452383bf7593e9e9"
    ),
    ActorStatePartition.INSTANCE_PLUGIN_SELECTION: PersistedStructure(
        digest="6f1e4b59fe566df9205d0caecdeee9dfdb263a6601e37d5c0bb8cafc77c77c68"
    ),
    ActorStatePartition.INSTANCE_RESOURCE: PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    ActorStatePartition.INSTANCE_SETTINGS: PersistedStructure(
        digest="b37137770d01bcc2ac3b14937966b94f83632cc651daf588dd62d4469d563706"  # pragma: allowlist secret
    ),
    ActorStatePartition.INSTANCE_SETTINGS_MODEL: PersistedStructure(
        digest="4082c6fe4a8168e461c07b9135aecc3aa3b66f2079b6ebb5f043ca1497a77a18"
    ),
    ActorStatePartition.INSTANCE_SETTINGS_SECRET_BINDING: PersistedStructure(
        digest="1adc0b53545b3b4c6b6d73f8d25796291c07977e28c3bb1b45a265f64d6216a7"
    ),
    ActorStatePartition.INSTANCE_SETUP: PersistedStructure(
        digest="d8d570a33c93811b932dbc913b181c8f4122e28f242ec9239fb6625567c6cbd3"
    ),
    ActorStatePartition.INSTANCE_WEBHOOK_DELIVERY: PersistedStructure(
        digest="7c763aab2bcbed67744f3ce4e92d5e9295d9713c0e77fd0987eeb8025ce9572b"
    ),
    ActorStatePartition.INSTANCE_WEBHOOK_ENDPOINT: PersistedStructure(
        digest="ba02576801c2b53170f5d4c1c4062692a65c3ed272be5a1a594ca60c5ffa484e"
    ),
    MessageName("communication.channel_closed"): PersistedStructure(
        digest="2f165b44694d8453179077be1305bddf4cf86bf232b3019efd72aa08b9f5cbdf"
    ),
    MessageName("communication.channel_created"): PersistedStructure(
        digest="00dc94812c6a28d0dfa1f471edc1753c876cd1ad00a8a25547de478b51cc7bbf"
    ),
    MessageName("communication.channel_renamed"): PersistedStructure(
        digest="13dfa7b822e9f2f09fc2969d079c8fabaf32cb82ae39e433233f1b9ff672d669"
    ),
    MessageName("communication.delivery_abandoned"): PersistedStructure(
        digest="8c87f1fe9b910fb063bd6d13562e9ce166594d10743604a396cc6c317d2fd069"
    ),
    MessageName("communication.delivery_attempted"): PersistedStructure(
        digest="31a464a075b5ce511ee5a0cad5ea8a8b40bdbee91d953d2061c8bdf72a02b2d5"
    ),
    MessageName("communication.delivery_failed"): PersistedStructure(
        digest="6cbe149b0891d195965de01194a532c3ee6b10487ab314a586f42379b21960bf"
    ),
    MessageName("communication.delivery_requested"): PersistedStructure(
        digest="a39d0012d6f9c01547b058f732b31df829bf8636e727664cd23b57714ccaa4ce"
    ),
    MessageName("communication.delivery_succeeded"): PersistedStructure(
        digest="bc8453bd4bcc373b03b2827962508d666ced3242e28355be028057ee4b6dcaba"
    ),
    MessageName("communication.endpoint_registered"): PersistedStructure(
        digest="2be276687f0b514425615bd8fdffb1f9f6ae393454e4639c98c15f61fa8aada6"
    ),
    MessageName("communication.endpoint_removed"): PersistedStructure(
        digest="d300d70d4aa860a4443afe848882e3211d7a39289884f0649adf6f96e7cd86a7"
    ),
    MessageName("communication.member_added"): PersistedStructure(
        digest="c5bf3a0617f250aac93d6ab73b4efbc85f21af288f19d7e2e0ebc3e257456565"
    ),
    MessageName("communication.member_removed"): PersistedStructure(
        digest="c5bf3a0617f250aac93d6ab73b4efbc85f21af288f19d7e2e0ebc3e257456565"
    ),
    MessageName("communication.message_posted"): PersistedStructure(
        digest="24ab2c005b86f1ff64c041a488393d4063288fea33ae1fa5a178862f5afb6e38"  # pragma: allowlist secret
    ),
    MessageName("communication.read_cursor_advanced"): PersistedStructure(
        digest="ebea9e46ad9feb1e2c475652f752698bac3885cbed2cb561a3cff715ed55575a"
    ),
    MessageName("context.builtin_plugins_upgraded"): PersistedStructure(
        digest="580831a154c999ee6e721f29fe54ff2cf28f6443033397f3296b7844c496305f"
    ),
    MessageName("context.changed"): PersistedStructure(
        digest="b2f355cbf0dc04fd1d4d4dc7c3087004b8ecc603c97fd38ba45f13025f15cd9d"
    ),
    MessageName("context.close_requested"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"  # pragma: allowlist secret
    ),
    MessageName("context.closed"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.controlled"): PersistedStructure(
        digest="f6187e99250741b2b60448da0a843d7cd275e102d81c004f22cf49af24511edf"
    ),
    MessageName("context.conversation_input_assigned"): PersistedStructure(
        digest="c57fd942187b31cd1d3136abfd5a9c58bc5bb1fcddb68e16d79f0fea0d08b14e"
    ),
    MessageName("context.metadata_changed"): PersistedStructure(
        digest="6f72509d4c036625826a69a89f29ef194da4c6e87cf18767b8835e0766a77925"
    ),
    MessageName("context.opened"): PersistedStructure(
        digest="652df8c93565508d1589e54f1433a3e3c54c2d2fe5ab794666b9ea32d15a7436"
    ),
    MessageName("context.permissions_changed"): PersistedStructure(
        digest="9378663b06cb60230f40adc912f71da8689e7fd0effd60e558dc29ba78042b9b"
    ),
    MessageName("context.plugin_bound"): PersistedStructure(
        digest="3a40ed6a083edb542a4a3019e5ac35062219f5ef4ba92aa8cfd88bb43919aad7"
    ),
    MessageName("context.plugin_configuration_released"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.plugin_configured"): PersistedStructure(
        digest="63485661942132d6dac36725787ef053084f4cc0e5239a4deca45eb3a9f745fb"
    ),
    MessageName("context.plugin_disabled"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.plugin_released"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.reclaim_archived"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.reference_attached"): PersistedStructure(
        digest="8f9955b97c75c23c3915a0c11a1db99a82001ccc4f4c102b211393cdcc566c7b"
    ),
    MessageName("context.reference_unlinked"): PersistedStructure(
        digest="45a8f04a70588ebb9e3a029afa0982c2272e14b1bcb2c48f01d7ff74233b33e2"
    ),
    MessageName("context.reopened"): PersistedStructure(
        digest="66b198aea813142dabeae00a1d349ec33734e804e2f919296a7b9e871d5eb0ac"
    ),
    MessageName("context.resource_exported"): PersistedStructure(
        digest="ddafe525e8c87962fbf2bbb1f8c97ebb9cb51d4a6839d3b0f2a8b30e878fa291"
    ),
    MessageName("context.result_delivered"): PersistedStructure(
        digest="6925297d9c54c8caec1bd89ea7d3559cca50b22bdad71a6073c969e3f573739f"  # pragma: allowlist secret
    ),
    MessageName("context.resource_grants_changed"): PersistedStructure(
        digest="1e7b57cdc2b494a571be71566385c1ff5ccc496bfc01b299fb7745d51e21ebd3"
    ),
    MessageName("context.resource_registered"): PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    MessageName("context.resource_removed"): PersistedStructure(
        digest="40d8f01b4512cf976f66f517c7b7b3091a0486d6ca0b1b64c5c3b70d1dd1af9a"
    ),
    MessageName("context.secret_changed"): PersistedStructure(
        digest="003fd76c93502ec11bd56c5fae49dda239b1b1c84a1460aeaf4da80d02fb3e0e"
    ),
    MessageName("context.settings_changed"): PersistedStructure(
        digest="b7dce3f3ce9feeb369e39a94561c3bc41eb161b69a86a72c96a4057eff780dc3"
    ),
    MessageName("email.binding_removed"): PersistedStructure(
        digest="5e82c9f991ac464e1dc85d49529771d5e1f278c207f28cd07c2d22bd949d0cd3"
    ),
    MessageName("email.binding_set"): PersistedStructure(
        digest="2afc7f769c363ba4a6d5a0f233948f8c2fd6657888ac3cb31283da3c11624163"
    ),
    MessageName("email.connection_registered"): PersistedStructure(
        digest="bb0d124498e25947130acdf2235646cc6a44a8478eb764685089afda5589dad0"
    ),
    MessageName("email.connection_removed"): PersistedStructure(
        digest="4c34dda5c6ee0af29c3369243f531c5a4ccd96f483249254ed611b5faec453f4"
    ),
    MessageName("event.fired"): PersistedStructure(
        digest="7d7d561454e777637c4656dabc87295f1c392a9e89c859b5e049980d19a0c876"
    ),
    MessageName("event.source_condition_failed"): PersistedStructure(
        digest="ceed7b5488eba62d270784e05a641b810c993d379e3396430b76e39971c4be2b"
    ),
    MessageName("event.timer_missed"): PersistedStructure(
        digest="5cc9d5af84cef5d1336376fdd786ff80ad5653db46ddf28a61ddbae9e7a28131"  # pragma: allowlist secret
    ),
    MessageName("event.source_item_refused"): PersistedStructure(
        digest="21ab18d9bd03e6863831edd90c609ef33cc846e2f83d67613a9e60c63df9fe4d"  # pragma: allowlist secret
    ),
    MessageName("event.source_restored"): PersistedStructure(
        digest="69f70d0e885c62cf883663855e2119cbb98310493439b832d32767f8425d2c3a"  # pragma: allowlist secret
    ),
    MessageName("event.source_unavailable"): PersistedStructure(
        digest="53fe88861f54b30c325d6b564ef3845509a9cd1a757fabd47e551609576eb20e"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_cancelled"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"
    ),
    MessageName("event.subscription_registered"): PersistedStructure(
        digest="4d7efb3f34a4caf8bbbd75a294016e35eabd36035b64b5a6bef2e23bb89233a8"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_resumed"): PersistedStructure(
        digest="f78e03deda291509776bef7775950c9f26d0c2a241d3d3fd9b8398e354d91a55"  # pragma: allowlist secret
    ),
    MessageName("event.subscription_updated"): PersistedStructure(
        digest="2128ddb83f39c6d0db8ce9625992ba94a34553c813896cb28be3536d5f25464f"  # pragma: allowlist secret
    ),
    MessageName("gateway.profile_registered"): PersistedStructure(
        digest="c689b5533a71e55c5cd332f679f1fc4f1451898dbb50575c71af906163f88ada"
    ),
    MessageName("gateway.profile_removed"): PersistedStructure(
        digest="0e4c6dc6eedecf00a9c5656ba04ddef078e414e8d6dadba34461373bf7546dbf"
    ),
    MessageName("gateway.im_discovery_reserved"): PersistedStructure(
        digest="175474c6bc230cd884f714cbbad3614e65f6a6863dec45345db2894c7b293e3f"
    ),
    MessageName("gateway.im_discovery_retained"): PersistedStructure(
        digest="127cb950ecd7c0cf4a566eac8d143f3e9af331ee35aaa31086ead78e82253d30"
    ),
    MessageName("gateway.im_discovery_consumed"): PersistedStructure(
        digest="45cdfcd625f616ca0cebc52ba36b6cc93b98ecbec3e3533788bca8bf920fe81e"
    ),
    MessageName("gateway.im_discovery_discarded"): PersistedStructure(
        digest="f2f241d651be29246623e6f39de3005cc4f66298eb4d49e2b2780672d09bcaed"
    ),
    MessageName("gateway.session_registered"): PersistedStructure(
        digest="bc6d64d7af1d8f5ec1cf9ff689eb8cf4d9e4d59e07eabc27fc7ea03e0eb7526c"
    ),
    MessageName("gateway.session_removed"): PersistedStructure(
        digest="8e3bf148ac0fff704e92470256a53e6cb2bb7ce18e04f9ec245e0039014b616c"
    ),
    MessageName("gateway.session_updated"): PersistedStructure(
        digest="bc6d64d7af1d8f5ec1cf9ff689eb8cf4d9e4d59e07eabc27fc7ea03e0eb7526c"
    ),
    MessageName("handle.ready"): PersistedStructure(
        digest="530a0f118c53f04a1ecaeb7a08967fc610bc74d6156e4eb30f9aa5c3e0161b6c"
    ),
    MessageName("instance.context_provisioning"): PersistedStructure(
        digest="e48617f520297c37bd3afc5d54bf77ea0105c4a7969d56b0fe314434f8a47a9d"
    ),
    MessageName("instance.context_ready"): PersistedStructure(
        digest="b6a3ca0c4ffc076ef1e93dae8d24bf1ab654f1ad22792f7d75e62cf190d6de12"
    ),
    MessageName("instance.context_tombstone"): PersistedStructure(
        digest="1f869d82036f2c09daddbbf70cd73c6372f35d84ec89c1e3c5c1a0c2b32d95ce"
    ),
    MessageName("instance.contexts_deleted"): PersistedStructure(
        digest="15efa8d219ba414f1e18c360200a74c781295067b620b9847dfdf983a8e44fc2"
    ),
    MessageName("instance.contexts_deleting"): PersistedStructure(
        digest="ea6cc0e23e3dbaac0eea31df2d9d49f1eb6063ffefa39e6322906521b2f2a477"
    ),
    MessageName("instance.plugin_activated"): PersistedStructure(
        digest="865447ac3f40c0c1786c304ef2030320b4d6e95612f1e9e56cac604c2d7efb2a"
    ),
    MessageName("instance.plugin_activation_failed"): PersistedStructure(
        digest="c535ec8175e9ea9bc5ac7977cd1350b5db68ac9d650239dd1671314797f2f822"
    ),
    MessageName("instance.plugin_admitted"): PersistedStructure(
        digest="6027a98258f9a6e1d7225bf76638b88cfab077ee579d7dff22aaa410bef97855"
    ),
    MessageName("instance.plugin_bound"): PersistedStructure(
        digest="f780acb6a865451f1e1f16d50cd9ffc6e7abfb5f3a477e270e25b59bef35dd09"
    ),
    MessageName("instance.plugin_configured"): PersistedStructure(
        digest="7a2ee2421e4661fedd5605ffcafc7770cc24ce6257464781db79e410cc2d359f"
    ),
    MessageName("instance.plugin_removed"): PersistedStructure(
        digest="9bddb6bc05412f26a162e100711346bfce1518b6fea87bfe7fd15f7c311a16a3"
    ),
    MessageName("instance.plugin_selected"): PersistedStructure(
        digest="6da22f3e977a1034b4997d0e2dc691381a516670bc0d7f32315b915b882e1f96"
    ),
    MessageName("instance.plugin_unbound"): PersistedStructure(
        digest="07b91c182c1eb8a91c5c96c997caa4aa9d31318532e4f51b7217c30b802f94bb"
    ),
    MessageName("instance.resource_registered"): PersistedStructure(
        digest="ef4c5edd079586ad3d43e1dccf51f016b77c611975aab6f304f607cc95b7dcce"
    ),
    MessageName("instance.resource_removed"): PersistedStructure(
        digest="40d8f01b4512cf976f66f517c7b7b3091a0486d6ca0b1b64c5c3b70d1dd1af9a"
    ),
    MessageName("instance.run_manifest_recorded"): PersistedStructure(
        digest="5ab1b3e999d2c94ca7910ccc4bcd34799a347a8f23de254323c341a89a432491"
    ),
    MessageName("instance.secret_binding_removed"): PersistedStructure(
        digest="edd9581cb05e7fa4e3fea3231f17901c1094f1997c359e35baaf5eaf8a138449"
    ),
    MessageName("instance.secret_binding_set"): PersistedStructure(
        digest="1adc0b53545b3b4c6b6d73f8d25796291c07977e28c3bb1b45a265f64d6216a7"
    ),
    MessageName("instance.settings_changed"): PersistedStructure(
        digest="9930019d22aad7ab75c83759c8ba60b24c237a88d4b0c41829dc8e8d2347c4a0"  # pragma: allowlist secret
    ),
    MessageName("instance.setup_phase_changed"): PersistedStructure(
        digest="2ba973ac769d010ebeff1befcca26975fcf9f1ad1b0b12b1bfb187cbddbe10ff"
    ),
    MessageName("observation.show"): PersistedStructure(
        digest="4ac7f1f2f2aab49b95d05f852b44d1810e47df57709da9bab5fd5b535db002b9"
    ),
    MessageName("run.admitted"): PersistedStructure(
        digest="78c495c28f74f7d0fa7a9cb1fef81ac95e4399caac2b8e3507f30648ce844b76"  # pragma: allowlist secret
    ),
    MessageName("run.cancel_requested"): PersistedStructure(
        digest="78c495c28f74f7d0fa7a9cb1fef81ac95e4399caac2b8e3507f30648ce844b76"  # pragma: allowlist secret
    ),
    MessageName("run.compression_requested"): PersistedStructure(
        digest="c44d7df56dea774e0c97c1b7f2a7831e4a9219509db64d447ab7c2304efba32f"
    ),
    MessageName("run.context_budget_unrelievable"): PersistedStructure(
        digest="5d2aaa4ea4d3225040a13c6fa484067a7f810d153696607ae19f0d235d86b006"
    ),
    MessageName("run.failed"): PersistedStructure(
        digest="78c495c28f74f7d0fa7a9cb1fef81ac95e4399caac2b8e3507f30648ce844b76"  # pragma: allowlist secret
    ),
    MessageName("run.maintenance_requested"): PersistedStructure(
        digest="2d4c86c1fdc9d44cfd13e715023e8ae64d62ba9ddb18eaecd19aea8abf9ed8f6"
    ),
    MessageName("run.named"): PersistedStructure(
        digest="d9d910ce00cfe9b0cc4459a442dfe948f4caa479c003f21764722705535c8c35"
    ),
    MessageName("run.opening_brief"): PersistedStructure(
        digest="bac19f63af0efaf5314f8ab583c13bdb4020199be05b6396dc33f9c88d4c2333"
    ),
    MessageName("run.pause_requested"): PersistedStructure(
        digest="78c495c28f74f7d0fa7a9cb1fef81ac95e4399caac2b8e3507f30648ce844b76"  # pragma: allowlist secret
    ),
    MessageName("run.skill_activated"): PersistedStructure(
        digest="b7019d8872c2b5b53f6449a9be6575f67d01901e5d4186cca57ccc467ce3eae4"
    ),
    MessageName("run.skill_deactivated"): PersistedStructure(
        digest="753540bf41a5fea64910b9d698d84f2f18a47a8c8f54067adf195257282f4012"
    ),
    MessageName("run.started"): PersistedStructure(
        digest="85fe4c72bbedd972c195d8b2ddc8601d68e7a8ec1793343a65963fb448d02378"  # pragma: allowlist secret
    ),
    MessageName("run.suspend_deadline_reached"): PersistedStructure(
        digest="e5fc666a9b6e781de493506e0c98a60a7424367f328f2aedadcd3952896ecd89"
    ),
    MessageName("runtime.gateway_connection.failed"): PersistedStructure(
        digest="1d5a6baf125798bc8d896db4bd1c426c0fb135112acd8f66881fef3d11f1fa83"
    ),
    MessageName("runtime.gateway_connection.ready"): PersistedStructure(
        digest="e2953710a9a52e182b9d56b59336048cad39fa5eaff1658078abc492c8bec5c0"
    ),
    MessageName("runtime.gateway_connection.stopped"): PersistedStructure(
        digest="751a365c91b7ae9cb50489f385c1afb37f3a2f29381447afe7c06e8420b59d1d"
    ),
    MessageName("schedule.cancelled"): PersistedStructure(
        digest="190b4cc397e19c24a3bd3014590975e6c3fabace88a4f57d8fc18e78e6494e5b"
    ),
    MessageName("schedule.fired"): PersistedStructure(
        digest="ac97ae0371a5952cd45bf77d4b96186c6c888dc00b234173b4f5a2540bcc81fd"
    ),
    MessageName("schedule.registered"): PersistedStructure(
        digest="3e0458467ba9be4d4640879c97beb27f0e263f4b05bd325a1ad303957d5734b1"
    ),
    MessageName("step.check_receipt"): PersistedStructure(
        digest="23fb351f9a9b0f1f91fabe535d131f32730c1ce7e37bdaa68e552ff2ce32a3f3"
    ),
    MessageName("step.exit_recorded"): PersistedStructure(
        digest="716dfedd463d29ea48206ccfef2d59e12bd6def5470309f049ed3023b98b6215"  # pragma: allowlist secret
    ),
    MessageName("step.started"): PersistedStructure(
        digest="86505e581f24cb70ea2592164293686f943732203bf004dde4f4623049c5a056"  # pragma: allowlist secret
    ),
    MessageName("syscall.authorization_noted"): PersistedStructure(
        digest="36eb4de3e7b1c631c2a60f66f693603386a405dced732b63776fccf4e2c729ee"
    ),
    MessageName("syscall.cancelled"): PersistedStructure(
        digest="011900f501694ec82e9bc12b08346fd60bd34155e0adcd4bedc2b2c3b95e3058"
    ),
    MessageName("syscall.execution_started"): PersistedStructure(
        digest="7eada1169be95f33a28dca6390fa5fcbd47f9f74461f89bb9b5d6dc74643627a"
    ),
    MessageName("syscall.failed"): PersistedStructure(
        digest="011900f501694ec82e9bc12b08346fd60bd34155e0adcd4bedc2b2c3b95e3058"
    ),
    MessageName("syscall.outcome_unknown"): PersistedStructure(
        digest="011900f501694ec82e9bc12b08346fd60bd34155e0adcd4bedc2b2c3b95e3058"
    ),
    MessageName("syscall.requested"): PersistedStructure(
        digest="bd480efaf17828f2474cc987f37f69bc5d2f5ae339de17095ae68055fb1841de"
    ),
    MessageName("syscall.succeeded"): PersistedStructure(
        digest="f51fb27205e88afe61c0a8ca70cbba755bf089848b65417704bdf4c12dff5315"
    ),
    MessageName("syscall.timed_out"): PersistedStructure(
        digest="011900f501694ec82e9bc12b08346fd60bd34155e0adcd4bedc2b2c3b95e3058"
    ),
    MessageName("webhook.delivery_received"): PersistedStructure(
        digest="44d19cba994cc5345e4bf9d5f17667bd4f9ec66e23a23cd07b3ab6be9a729d11"
    ),
    MessageName("webhook.delivery_routed"): PersistedStructure(
        digest="3b3ed3a0170ef98363d86b78d33e25ba0d9f511a4a4d4091f522a7aed5f64097"
    ),
    MessageName("webhook.endpoint_registered"): PersistedStructure(
        digest="64bd74e7610d777cb21bd2e16ee0475fc5f5ca9618a8601fcd7e8c441e280c71"
    ),
    MessageName("webhook.endpoint_removed"): PersistedStructure(
        digest="1d7d0abc0c6b5d38c60c1d4675d5af213f21169cf733286e032f718e802e717f"
    ),
    MessageName("webhook.event_target_attached"): PersistedStructure(
        digest="2b7b6e68f3ae66fc9cf5a4ee6a475e9372b94c86abf96d6f660f8f86e8e035d4"
    ),
    MessageName("webhook.event_target_detached"): PersistedStructure(
        digest="2b7b6e68f3ae66fc9cf5a4ee6a475e9372b94c86abf96d6f660f8f86e8e035d4"
    ),
    MessageName("webhook.target_outcome_recorded"): PersistedStructure(
        digest="01c8e0bd67bf3ce4dbef3387487cbcdb5d34535e19dd1ca80f663406b2ddc415"
    ),
    MessageName("work.cancelled"): PersistedStructure(
        digest="da4bcf654abd697f179f171322b79ebc1f88a83e64f7555eeb87a7936412bf80"
    ),
    MessageName("work.completed"): PersistedStructure(
        digest="6a01081b521e86fd680045726a8564f6dfcd38dff3ad89867734b3be207597dc"
    ),
    MessageName("work.created"): PersistedStructure(
        digest="bf7606c2b708098939d39503a9bfdd2a7e56a8ddefbb4dd4a28ef93018da82fe"
    ),
    MessageName("work.updated"): PersistedStructure(
        digest="b77c79ef52de308eaac2300702017442ac833206c985b6d30d66583c836f16e1"
    ),
    MessageName("work.started"): PersistedStructure(
        digest="1e8fd507cc99cfcbede5af2580358099da188f021051ee48bd387ac3c10626e0"
    ),
    MessageName("work.wait.condition_failed"): PersistedStructure(
        digest="1c476dc404a2f3fe6171da878948be80a883a33ee52b6288ae000e24f7087791"
    ),
    MessageName("work.wait.deadline_noticed"): PersistedStructure(
        digest="da1c9a11fcb0d9cf04cceddbf2b3eeba3e4fba960a524e3c5e766d4c2a00e157"
    ),
    MessageName("work.wait.registered"): PersistedStructure(
        digest="d8b544a73e0fda8e3e2d1ea364b23a2b2dee6312ee60097e95be0940eac41476"
    ),
    MessageName("work.wait.reply_refused"): PersistedStructure(
        digest="93cae5440ab5e0af14bfbbdacd27910418c0841b3c3cac34056471f62ba19272"
    ),
    MessageName("work.wait.resolved"): PersistedStructure(
        digest="1f13909d99f443c025474a8361ef595ac507aa5373f766cfe18c2092c16b18e3"
    ),
    MessageName("work.wait.withdrawn"): PersistedStructure(
        digest="da1c9a11fcb0d9cf04cceddbf2b3eeba3e4fba960a524e3c5e766d4c2a00e157"
    ),
    MessageName("context.creation_activated"): PersistedStructure(
        digest="c80e68bb256de574a4355c012ef8235e0e319cde0c0c01b04905bd6f6a28a376"
    ),
    MessageName("context.message_received"): PersistedStructure(
        digest="fa6fa095b8c13dcae37de3f22598fcee3b2694392bc461933532cc6da2042063"
    ),
    ActorStatePartition.CONTEXT_RUN_CONFIGURATION: PersistedStructure(
        digest="b69ca9f30fd353e3f90f23ba7314bec95447f1d7a9407c5291833892bbd2c516"  # pragma: allowlist secret
    ),
}
