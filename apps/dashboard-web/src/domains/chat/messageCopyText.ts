import { t } from "@/infra/i18n/t";
import { approvalTitle } from "@/infra/i18n/systemLabels";
import type {
  ChannelChatEventViewModel,
  InteractionRequestView,
  InteractionResponseView,
} from "./channelChatViewModel";

function visibleLines(values: readonly string[]): string {
  return values.map((value) => value.trim()).filter((value) => value !== "").join("\n");
}

function requestCopyText(request: InteractionRequestView): string | null {
  if (request.intent === "collect_secret") {
    return null;
  }
  if (request.intent === "approval") {
    return visibleLines([
      approvalTitle(request.title, request.permissions),
      ...request.permissions.map((permission) => permission.reason),
    ]);
  }
  const common = [request.title, request.body];
  if (request.intent === "confirmation") {
    return visibleLines(common);
  }
  if (request.intent === "collect_input") {
    return visibleLines([...common, ...request.fields.map((field) => field.label)]);
  }
  return visibleLines([
    ...common,
    request.question,
    ...request.options.map((option) => option.label),
  ]);
}

function responseCopyText(
  request: InteractionRequestView,
  response: InteractionResponseView,
): string | null {
  if (request.intent !== response.intent || response.intent === "collect_secret") {
    return null;
  }
  if (response.intent === "approval" && request.intent === "approval") {
    return visibleLines([approvalTitle(request.title, request.permissions), response.decision, response.comment]);
  }
  if (response.intent === "confirmation" && request.intent === "confirmation") {
    return [
      request.title.trim(),
      response.confirmed ? t("chat.interactionCards.yesLabel") : t("chat.interactionCards.noLabel"),
      response.comment.trim(),
    ].filter((value) => value !== "").join("\n");
  }
  if (response.intent === "collect_input" && request.intent === "collect_input") {
    return visibleLines([
      request.title,
      ...(response.rejected ? [t("chat.interactionCards.rejectedValue")] : response.answers.map((answer) => answer.value)),
      response.comment,
    ]);
  }
  if (response.intent === "choose_one" && request.intent === "choose_one") {
    const selected = request.options.find(
      (option) => option.value === response.selected_value,
    );
    return visibleLines([request.title, selected?.label ?? response.selected_value ?? "", response.custom_text ?? ""]);
  }
  if (response.intent === "choose_many" && request.intent === "choose_many") {
    return visibleLines([
      request.title,
      ...response.selected_values.map(
        (value) =>
          request.options.find((option) => option.value === value)?.label ?? value,
      ),
      response.custom_text,
    ]);
  }
  return null;
}

export function messageCopyText(
  event: ChannelChatEventViewModel,
  parent: ChannelChatEventViewModel | null = null,
): string | null {
  if (event.interactionRequest !== null) {
    return requestCopyText(event.interactionRequest);
  }
  if (
    event.interactionResponse !== null &&
    parent?.interactionRequest !== null &&
    parent !== null
  ) {
    return responseCopyText(parent.interactionRequest, event.interactionResponse);
  }
  const text = visibleLines([
    event.body,
    ...event.attachments.map((attachment) => attachment.name),
  ]);
  return text === "" ? null : text;
}
