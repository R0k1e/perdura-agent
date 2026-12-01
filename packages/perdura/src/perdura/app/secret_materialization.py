"""Select an exact current binding before authorized Host-only value use."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    MessagingCredentialAdmissionOrigin,
    authenticated_setup_proof_holds,
)
from perdura.abi.plugin.email_credentials import (
    MicrosoftSignInRequired,
    prepare_email_credentials,
)
from perdura.abi.plugin.im_profile import (
    IMPluginConfig,
    IMPluginProfileConfig,
    resolve_im_profile_owner,
)
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBinding,
    MaterializedSecretBindings,
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import SecretBindingMetadata, SecretResolverPort
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
    plugin_config_value_source,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginContentDigest,
    PluginName,
    SecretRevision,
)


@dataclass(frozen=True)
class SelectedSecretMaterialization:
    binding: SecretBindingMetadata
    address: SecretBindingKey
    revision: SecretRevision


@dataclass(frozen=True)
class SelectedMessagingCredentialAdmission:
    admission: MessagingCredentialAdmission
    configuration_message_id: MessageId


def select_messaging_profile(
    account: MessagingAccountPermissionObject,
    *,
    configuration: ResolvedContext,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> tuple[IMPluginProfileConfig, PluginContentDigest]:
    name = PluginName(account.platform)
    selected = next((item for item in configuration.plugins if item.name == name), None)
    if (
        selected is None
        or selected.binding is None
        or account.instance_id != LOCAL_INSTANCE_ID
    ):
        raise PermissionError("Messaging account has no actual admitted Plugin binding")
    effective = effective_context_plugin_configuration(
        configuration, name, inheritance_units=inheritance_units
    )
    if effective.config is None:
        raise PermissionError("Messaging account has no selected configuration")
    owner = resolve_im_profile_owner(
        tuple(plugin_config_value_source(item) for item in effective.value_sources),
        name=account.profile_name,
    )
    if owner != account.owner:
        raise PermissionError(
            "Messaging account differs from its actual declaring owner"
        )
    profile = next(
        (
            item
            for item in IMPluginConfig.model_validate(effective.config.values).profiles
            if item.name == account.profile_name
        ),
        None,
    )
    if profile is None or not profile.enabled:
        raise PermissionError("Messaging account has no enabled selected profile")
    if account.platform == "email":
        actual = email_account_from_profile(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            name=profile.name,
            profile=profile.fields,
        )
    else:
        identity = profile.account_identity
        if identity is None:
            raise PermissionError(
                "Messaging account has no public authenticated identity"
            )
        actual = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            platform=account.platform,
            profile_name=profile.name,
            account_identity=identity.principal,
            service_identity=identity.service,
        )
    if actual != account:
        raise PermissionError(
            "Messaging account differs from its selected public identity or service"
        )
    return profile, selected.binding.content_digest


def select_messaging_binding_configuration(
    account: MessagingAccountPermissionObject | None,
    *,
    configuration: ResolvedContext,
    lineage: ContextLineage,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    resolve_lineage: Callable[[ContextLineage], ResolvedContext],
) -> ResolvedContext | None:
    """Use the selected profile's actual declaring namespace, without fallback."""
    if account is None:
        return configuration
    select_messaging_profile(
        account, configuration=configuration, inheritance_units=inheritance_units
    )
    if account.owner.scope is OwnerScopeKind.INSTANCE:
        return None
    for index, record in enumerate(lineage.nodes):
        if str(record.context_id) == account.owner.owner_id:
            return resolve_lineage(
                lineage.model_copy(update={"nodes": lineage.nodes[: index + 1]})
            )
    raise PermissionError(
        "Messaging profile declaring Context is outside the actual lineage"
    )


def select_messaging_secret_bindings(
    account: MessagingAccountPermissionObject,
    *,
    configuration: ResolvedContext,
    binding_configuration: ResolvedContext | None,
    instance: InstanceState,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> dict[str, SecretBindingMetadata]:
    """Project only the actual selected profile's credential references."""
    profile, _digest = select_messaging_profile(
        account, configuration=configuration, inheritance_units=inheritance_units
    )
    if account.owner.scope is OwnerScopeKind.INSTANCE:
        candidates = {
            str(item.name): SecretBindingMetadata(
                name=item.name,
                owner=IMProfileOwner.instance(),
                binding_identity=item.binding_identity,
            )
            for item in instance.settings.secret_bindings
        }
    else:
        if (
            binding_configuration is None
            or str(binding_configuration.lineage[-1].context_id)
            != account.owner.owner_id
        ):
            raise PermissionError(
                "Messaging credentials require their actual declaring Context lineage"
            )
        candidates = {
            str(item.name): SecretBindingMetadata(
                name=item.name,
                owner=IMProfileOwner.context(item.origin.context_id),
                binding_identity=item.binding.binding_identity,
            )
            for item in binding_configuration.secrets
            if item.binding is not None
        }
    if account.platform == "email":
        selected = prepare_email_credentials(
            {**profile.fields, **profile.secret_refs}, candidates
        ).bindings
    else:
        selected = tuple(
            candidates.get(str(reference.name))
            for reference in profile.secret_refs.values()
        )
    if any(item is None for item in selected):
        raise PermissionError(
            "Selected messaging credential has no actual binding metadata"
        )
    return {str(item.name): item for item in selected if item is not None}


def select_messaging_credential_admission(
    account: MessagingAccountPermissionObject,
    *,
    configuration: ResolvedContext,
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
) -> SelectedMessagingCredentialAdmission | None:
    """Keep the original selected record's proof; never copy it to the leaf."""
    _profile, digest = select_messaging_profile(
        account, configuration=configuration, inheritance_units=inheritance_units
    )
    name = PluginName(account.platform)
    owner = account.owner
    records = (
        configuration.instance_configurations
        if owner.scope is OwnerScopeKind.INSTANCE
        else tuple(
            record
            for scope in configuration.configuration_scopes
            if str(scope.origin.context_id) == owner.owner_id
            for record in scope.configurations
        )
    )
    for record in records:
        if record.name != name or record.config.content_digest != digest:
            continue
        matches = tuple(
            item for item in record.credential_admissions if item.account == account
        )
        admission = next(
            (
                item
                for item in matches
                if item.origin is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            ),
            matches[0] if matches else None,
        )
        if admission is not None:
            return SelectedMessagingCredentialAdmission(
                admission=admission,
                configuration_message_id=record.configuration_message_id,
            )
    return None


def materialized_secret_resolver(values: MaterializedSecretBindings) -> SecretResolver:
    """Substitute only the private values already admitted by the Host port."""
    return SecretResolver(
        resolve_instance_secret=values.resolve,
        binding_metadata=values.binding_metadata,
    )


def _require_current_messaging_admission(
    selected: SelectedMessagingCredentialAdmission,
    *,
    configuration: ResolvedContext | None,
    instance: InstanceState,
) -> None:
    """Authentication follows actual value revisions, not permission identity."""
    admission = selected.admission
    revisions = {
        item.field_name: item.revision for item in admission.verified_revisions or ()
    }
    credentials = {item.field_name: item.binding for item in admission.credentials}
    for field_name in admission.authenticated_credential_fields:
        metadata = credentials.get(field_name)
        if metadata is None or field_name not in revisions:
            break
        try:
            actual = select_secret_materialization(
                metadata, configuration=configuration, instance=instance
            )
        except PermissionError:
            break
        if actual.revision != revisions[field_name]:
            break
    else:
        return
    if admission.account.platform == "email" and admission.is_account_setup_proof:
        raise MicrosoftSignInRequired()
    raise PermissionError("Messaging authentication evidence changed before use")


def current_secret_binding(
    name: str,
    *,
    configuration: ResolvedContext,
    instance: InstanceState,
) -> SecretBindingMetadata | None:
    """The binding a reference to ``name`` selects now for this Context.

    A binding declared in the Context's lineage wins over an Instance one, and a
    lineage entry without a binding is an explicit none that no Instance binding
    replaces. The result is the request ``select_secret_materialization`` checks.
    """
    selected = next((item for item in configuration.secrets if item.name == name), None)
    if selected is not None:
        if selected.binding is None:
            return None
        return SecretBindingMetadata(
            name=selected.name,
            owner=IMProfileOwner.context(selected.origin.context_id),
            binding_identity=selected.binding.binding_identity,
        )
    instance_binding = next(
        (item for item in instance.settings.secret_bindings if item.name == name),
        None,
    )
    if instance_binding is None:
        return None
    return SecretBindingMetadata(
        name=instance_binding.name,
        owner=IMProfileOwner.instance(),
        binding_identity=instance_binding.binding_identity,
    )


def select_secret_materialization(
    requested: SecretBindingMetadata,
    *,
    configuration: ResolvedContext | None,
    instance: InstanceState,
) -> SelectedSecretMaterialization:
    """Use actual selected records, never a name-based fallback or old revision."""
    if requested.owner.scope is OwnerScopeKind.INSTANCE:
        selected = next(
            (
                item
                for item in instance.settings.secret_bindings
                if item.name == requested.name
            ),
            None,
        )
        if selected is not None:
            metadata = SecretBindingMetadata(
                name=selected.name,
                owner=IMProfileOwner.instance(),
                binding_identity=selected.binding_identity,
            )
            if metadata == requested:
                return SelectedSecretMaterialization(
                    binding=metadata,
                    address=SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.INSTANCE,
                        owner_id=str(LOCAL_INSTANCE_ID),
                        name=str(metadata.name),
                    ),
                    revision=selected.revision,
                )
    else:
        if configuration is None:
            raise PermissionError(
                "Context secret use requires its actual declaring lineage"
            )
        selected_context = next(
            (item for item in configuration.secrets if item.name == requested.name),
            None,
        )
        if selected_context is not None and selected_context.binding is not None:
            metadata = SecretBindingMetadata(
                name=selected_context.name,
                owner=IMProfileOwner.context(selected_context.origin.context_id),
                binding_identity=selected_context.binding.binding_identity,
            )
            if metadata == requested:
                return SelectedSecretMaterialization(
                    binding=metadata,
                    address=SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.CONTEXT,
                        owner_id=metadata.owner.owner_id,
                        name=str(metadata.name),
                    ),
                    revision=selected_context.binding.revision,
                )
    raise PermissionError("Secret binding changed before Host materialization")


@dataclass(frozen=True)
class SelectedServiceCredentials:
    """Current Host-selected source metadata, not a caller's admission proof."""

    target: ServicePermissionObject
    bindings: tuple[SecretBindingMetadata, ...]
    model_id: str | None = None


@dataclass(frozen=True)
class _SecretAdmission:
    service: SelectedServiceCredentials | None
    bundle: SelectedMessagingCredentialAdmission | None


async def authorize_current_secrets(
    request: SecretMaterializationRequest,
    *,
    context_id: ContextId,
    current_configuration: Callable[[], ResolvedContext],
    binding_configuration: Callable[[ResolvedContext], ResolvedContext | None],
    instance_state: Callable[[], InstanceState],
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    authorize: Callable[
        [
            tuple[PermissionRequirement, ...],
            tuple[PermissionRequirement, ...],
            PermissionDisclosureContext,
        ],
        Awaitable[None],
    ],
    configured_service: Callable[[ResolvedContext], SelectedServiceCredentials | None]
    | None = None,
) -> _SecretAdmission:
    """Authorize current selected metadata without resolving secret values."""
    configuration = current_configuration()
    service = None
    if request.service is not None:
        if configured_service is None:
            raise PermissionError("Configured service source is unavailable")
        service = configured_service(configuration)
        if (
            service is None
            or service.target != request.service
            or request.bindings != service.bindings
        ):
            raise PermissionError("Configured search service or credential changed")
    selected_configuration = binding_configuration(configuration)
    selected = tuple(
        select_secret_materialization(
            binding, configuration=selected_configuration, instance=instance_state()
        )
        for binding in request.bindings
    )
    requirements = tuple(
        PermissionRequirement(
            object=secret_binding_object(LOCAL_INSTANCE_ID, item.binding),
            level=PermissionLevel.READ,
        )
        for item in selected
    )
    ownership = tuple(
        requirement
        for item, requirement in zip(selected, requirements, strict=True)
        if item.binding.owner == IMProfileOwner.context(context_id)
    )
    bundle = None
    if request.service is not None:
        requirements = (
            PermissionRequirement(object=request.service, level=PermissionLevel.READ),
            *requirements,
        )
    if request.account is not None:
        if request.account.instance_id != LOCAL_INSTANCE_ID:
            raise PermissionError("Messaging credentials belong to another Instance")
        bundle = select_messaging_credential_admission(
            request.account,
            configuration=configuration,
            inheritance_units=inheritance_units,
        )
        if bundle is not None:
            _require_current_messaging_admission(
                bundle, configuration=selected_configuration, instance=instance_state()
            )
            admitted = tuple(item.binding for item in bundle.admission.credentials)
            ownership = (
                *ownership,
                *(
                    requirement
                    for item, requirement in zip(selected, requirements, strict=True)
                    if item.binding in admitted and requirement not in ownership
                ),
            )
        account_requirement = PermissionRequirement(
            object=request.account, level=PermissionLevel.READ
        )
        if (
            bundle is not None
            and bundle.admission.origin
            is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            and request.account.owner == IMProfileOwner.context(context_id)
        ):
            profile, _digest = select_messaging_profile(
                request.account,
                configuration=configuration,
                inheritance_units=inheritance_units,
            )
            revisions = {
                str(item.name): item.binding.revision
                for item in configuration.secrets
                if item.binding is not None
                and str(item.origin.context_id) == str(context_id)
            }
            # Operator-written configuration and credential bytes are not proof.
            # A changed profile, reference, or revision is structural.
            if not authenticated_setup_proof_holds(
                account=request.account,
                profile=profile,
                admission=bundle.admission,
                owner_context_id=str(context_id),
                current_revisions=revisions,
            ):
                raise PermissionError(
                    "Messaging authentication evidence changed before use"
                )
            ownership = (*ownership, account_requirement)
        requirements = (account_requirement, *requirements)
    disclosure = (
        PermissionDisclosureContext()
        if service is None or service.model_id is None
        else PermissionDisclosureContext(
            kind=PermissionDisclosure.MODEL_CONFIGURATION, model_id=service.model_id
        )
    )
    await authorize(requirements, ownership, disclosure)
    return _SecretAdmission(service, bundle)


async def materialize_current_secrets(
    request: SecretMaterializationRequest,
    *,
    context_id: ContextId,
    current_configuration: Callable[[], ResolvedContext],
    binding_configuration: Callable[[ResolvedContext], ResolvedContext | None],
    instance_state: Callable[[], InstanceState],
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    authorize: Callable[
        [
            tuple[PermissionRequirement, ...],
            tuple[PermissionRequirement, ...],
            PermissionDisclosureContext,
        ],
        Awaitable[None],
    ],
    backend: SecretOperationPort,
    configured_service: Callable[[ResolvedContext], SelectedServiceCredentials | None]
    | None = None,
) -> SecretResolverPort:
    """Materialize beneath a held current source and its sole resolver admission.

    Active Run and committed native-effect owners provide their own validated
    source admission. Both consume this same binding, authentication-revision
    and private value boundary; no caller flag confers authority.
    """
    admission = await authorize_current_secrets(
        request,
        context_id=context_id,
        current_configuration=current_configuration,
        binding_configuration=binding_configuration,
        instance_state=instance_state,
        inheritance_units=inheritance_units,
        authorize=authorize,
        configured_service=configured_service,
    )
    service, bundle = admission.service, admission.bundle
    # A Context source is held by its graph coordinator. Instance records may
    # advance during admission, so reselect every lifetime and authentication
    # association immediately before this synchronous value boundary.
    current = current_configuration()
    if configured_service is not None and request.service is not None:
        if configured_service(current) != service:
            raise PermissionError("Configured search service changed before value use")
    current_bindings = binding_configuration(current)
    if request.account is not None and bundle != select_messaging_credential_admission(
        request.account, configuration=current, inheritance_units=inheritance_units
    ):
        raise PermissionError("Messaging credential admission changed before use")
    if bundle is not None:
        _require_current_messaging_admission(
            bundle, configuration=current_bindings, instance=instance_state()
        )
    values: list[MaterializedSecretBinding] = []
    for binding in request.bindings:
        actual = select_secret_materialization(
            binding, configuration=current_bindings, instance=instance_state()
        )
        value = backend.resolve(actual.address, actual.revision)
        if value is None:
            raise RuntimeError("The admitted secret value is unavailable")
        values.append(MaterializedSecretBinding(binding=actual.binding, value=value))
    return materialized_secret_resolver(MaterializedSecretBindings(tuple(values)))
