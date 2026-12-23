"""Reviewed persisted shapes of the Instance partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.INSTANCE_DASHBOARD_SEEN: PersistedStructure(
        digest="15e5f92be320c6e393a26e1e39b6d8e9c9fc6e5e8030e6b275fcbdb34286ea16"  # pragma: allowlist secret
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
        digest="8b9ffa836e9943b77f00a69dd91ea8ed5d2dfb5c80ea94ea4aa57aec7e5a5c30"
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
        digest="6f02658a2ac1afe3efdd217b7e29c9815cf95b7f3ce01b75c2d3489b7e32504b"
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
    MessageName("instance.dashboard_seen_recorded"): PersistedStructure(
        digest="e1a9c321227dac163ec339d402bf43ed083ee5685ad86cd59abeb7d70ebf413f"  # pragma: allowlist secret
    ),
    MessageName("email.binding_removed"): PersistedStructure(
        digest="5e82c9f991ac464e1dc85d49529771d5e1f278c207f28cd07c2d22bd949d0cd3"
    ),
    MessageName("email.binding_set"): PersistedStructure(
        digest="2afc7f769c363ba4a6d5a0f233948f8c2fd6657888ac3cb31283da3c11624163"
    ),
    MessageName("email.connection_registered"): PersistedStructure(
        digest="5e86c9800740d8428077b5850b3f7949fef7f7f4dc891e085620a74a77fc5780"
    ),
    MessageName("email.connection_removed"): PersistedStructure(
        digest="4c34dda5c6ee0af29c3369243f531c5a4ccd96f483249254ed611b5faec453f4"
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
    MessageName("instance.context_provisioning"): PersistedStructure(
        digest="1a080f8f60905f320ceeb1adaa9c76d6ebef49d2beb5a4fe62d8d4a2896cc54c"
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
        digest="3470ca90cb4aeddef4c5e74665a48f1c530ad09c7650dbc7fe00598439187818"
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
        digest="b924f9f2a8e05a4f0a345e57d8b325fb8328cde2023031e8cd2442856fc6265f"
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
    MessageName("runtime.gateway_connection.failed"): PersistedStructure(
        digest="1d5a6baf125798bc8d896db4bd1c426c0fb135112acd8f66881fef3d11f1fa83"
    ),
    MessageName("runtime.gateway_connection.ready"): PersistedStructure(
        digest="e2953710a9a52e182b9d56b59336048cad39fa5eaff1658078abc492c8bec5c0"
    ),
    MessageName("runtime.gateway_connection.stopped"): PersistedStructure(
        digest="751a365c91b7ae9cb50489f385c1afb37f3a2f29381447afe7c06e8420b59d1d"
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
}
