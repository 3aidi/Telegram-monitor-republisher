"""Test suite aggregator: classes live in tests/ (split by domain).

CI runs `python -m unittest test_system`; importing the classes here keeps
that command running the full suite.
"""

from tests.test_monitor import TestMonitorSystem  # noqa: F401
from tests.test_destinations import TestDestinationsForwarding  # noqa: F401
from tests.test_admin_handlers import TestPhase5Handlers  # noqa: F401
from tests.test_headers import TestCustomEmojiHeaders  # noqa: F401
from tests.test_forwarders import TestForwardDedicatedAccount  # noqa: F401
from tests.test_main_channel import MainChannelConfigTests  # noqa: F401
from tests.test_harden import TestHardenTasks  # noqa: F401
from tests.test_latency import TestLatencyAndDelaysPerformance  # noqa: F401
from tests.test_phase2 import TestPhase2Verification  # noqa: F401
from tests.test_skip_pending import TestSkipAllAndPendingExpiration  # noqa: F401
from tests.test_multi_account import TestJoinedDestinationGroupMultiAccount  # noqa: F401
from tests.test_login_redaction import TestLoginSecretRedaction  # noqa: F401
from tests.test_single_instance import TestSingleInstanceGuard  # noqa: F401
from tests.test_ecosystem import TestEcosystemQuickWins  # noqa: F401
from tests.test_admin_ux import TestAdminUxReorg, TestUiRedesign  # noqa: F401
from tests.test_gemini_fallback import TestGeminiFallback  # noqa: F401
from tests.test_deep_audit import TestDeepAuditAi, TestDeepAuditDb  # noqa: F401
from tests.test_ai_speed import (  # noqa: F401
    TestConcurrency,
    TestPromptInvariants,
    TestProviderCountersOnStatus,
)
from tests.test_photos import TestPhotoReview  # noqa: F401
from tests.test_forwarding_reliability import TestForwardingReliability  # noqa: F401
from tests.test_edit_in_place import (  # noqa: F401
    TestEditInPlaceHelper,
    TestEditInPlaceNavigation,
)

from tests.test_rich_messages import (  # noqa: F401
    TestBotOwnMessageNotUnauthorized,
    TestRichBuilder,
    TestRichTablePhoneFit,
)

from tests.test_chat_picker import TestChatPicker  # noqa: F401
from tests.test_ui_v3 import TestUiV3  # noqa: F401

if __name__ == "__main__":
    import unittest

    unittest.main()
