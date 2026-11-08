"use client";

import type { ChatMessage as ChatMsg } from "@/lib/hooks";

import { AssistantMessageRenderer, UserMessageRenderer } from "./chat-message/plain-renderers";

interface Props {
  message: ChatMsg;
  onEdit?: (message: ChatMsg) => void;
}

export function ChatMessage({ message, onEdit }: Props) {
  return message.role === "user"
    ? <UserMessageRenderer message={message} onEdit={onEdit} />
    : <AssistantMessageRenderer message={message} />;
}
