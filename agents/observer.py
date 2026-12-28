"""Restricted Alice Expert agent for read-only engineering cycle observation.

This agent deliberately reuses the upstream Expert preset but publishes only
the base chat and chat-rendering capabilities. In particular it does NOT send
TJeevesCapability, Alice Apps capabilities, or any client-defined tool schema.
The dedicated gateway route calls it through AliceAgentManager directly; it
does not enter ExpertBridge or the local MCP/tool registry.
"""

from __future__ import annotations

from typing import Any, Dict, List

from agents.expert import ExpertAgent


class ObserverAgent(ExpertAgent):
    id = "observer"
    name = "Engineering Cycle Observer"
    aliases = ["engineering observer", "cycle observer", "observer"]
    description = "Read-only observer for bounded engineering cycle and watchdog reports."
    timeout = 300.0

    def build_experiments(self) -> List[str]:
        """Keep only the upstream standalone Expert protocol; no skill rollout flags."""
        return ["standalone_alice_2_0"]

    def build_supported_features(self) -> List[str]:
        """Text-only feature negotiation for the observer endpoint."""
        return ["supports_streaming_response", "supports_markdown_response"]

    def build_capabilities(self, dialog_id: str, uuid: str) -> List[Dict[str, Any]]:
        """Expose presentation-only chat capabilities, never tool capabilities.

        Do not call ``ExpertAgent.build_capabilities`` here: that method adds
        TJeevesCapability, which enables server-side Expert tools. The
        upstream preset remains agents_RnServiceAliceExpert through the
        inherited ``preset`` attribute, while this capability envelope asks
        for plain text chat only.
        """
        return [
            {
                "@type": "type.googleapis.com/NAlice.TAliceCapability",
                "meta": {},
                "parameters": {},
                "state": {},
            },
            {
                "@type": "type.googleapis.com/NAlice.TAliceChatCapability",
                "meta": {"supported_directives": []},
                "parameters": {
                    "supports_rich_answers": False,
                    "supports_rich_suggests": False,
                    "supports_rich_summary": False,
                },
                "state": {
                    "navigation_state": {
                        "topmost_navigation_entry": {
                            "id": "chat",
                            "type": "Chat",
                            "title": "Engineering Cycle Observer",
                            "can_navigate_back": False,
                        }
                    },
                    "active_chat_dialog_context": {
                        "dialog_id": dialog_id,
                        "dialog_type": "DEDICATED_CHAT",
                        "alice2_mode_info": {
                            "preset": self.preset,
                            "mode": self.mode,
                        },
                    },
                },
            },
        ]
