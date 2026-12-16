package com.bluesmart.recorder.blue

import com.bluesmart.recorder.ui.blue.isOwnPlanGroup
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SecretaryApiTest {

    @Test fun conversationsParseRows() {
        val json = JSONObject(
            """
            {
              "current_ref": "2026-11-20#002",
              "conversations": [
                {"ref": "2026-11-20#002", "title": "Planning", "msg_count": 12, "busy": true, "queued": 2,
                 "agent": "claude", "model": "sonnet"},
                {"ref": "2026-11-20#001", "title": null, "msg_count": 3, "agent": "devin", "model": null},
                {"ref": "2026-11-19#007", "msg_count": 40}
              ]
            }
            """.trimIndent()
        )
        val items = parseConversations(json)
        assertEquals(3, items.size)
        assertEquals("2026-11-20#002", items[0].ref)
        assertEquals("Planning", items[0].title)
        assertEquals(12, items[0].msgCount)
        assertTrue(items[0].busy)
        assertEquals(2, items[0].queued)
        assertEquals("claude", items[0].agent)
        assertEquals("sonnet", items[0].model)
        assertNull(items[1].title)
        assertFalse(items[1].busy)
        assertEquals(0, items[1].queued)
        assertEquals("devin", items[1].agent)
        assertNull(items[1].model)
        // Rows from before per-conversation agents carry neither.
        assertNull(items[2].agent)
        assertNull(items[2].model)
    }

    @Test fun conversationsEmptyWhenAbsent() {
        assertTrue(parseConversations(JSONObject("{}")).isEmpty())
    }

    @Test fun conversationsSkipsRowsWithoutRef() {
        val json = JSONObject("""{"conversations": [{"title": "no ref"}, {"ref": "2026-11-20#001"}]}""")
        val items = parseConversations(json)
        assertEquals(1, items.size)
        assertEquals("2026-11-20#001", items[0].ref)
    }

    @Test fun planGroupsParseDraftsAndDispatch() {
        val json = JSONObject(
            """
            {
              "groups": [
                {
                  "key": "2026-11-20-002", "label": "Planning", "ref": "2026-11-20#002", "current": true,
                  "plans": [
                    {
                      "path": "docs/plans/2026-11-20-002/scroll-fix.md",
                      "name": "2026-11-20-002/scroll-fix.md",
                      "modified": "2026-11-20T15:04:03",
                      "dispatch": {"id": "d1", "done": true, "state": "done", "agent": "devin", "blue_id": "b1"}
                    },
                    {
                      "path": "docs/plans/2026-11-20-002/other.md",
                      "name": "2026-11-20-002/other.md",
                      "modified": "2026-11-20T16:00:00",
                      "dispatch": null
                    }
                  ]
                },
                {"key": "unscoped", "label": "Unscoped", "ref": null, "current": false, "plans": []}
              ]
            }
            """.trimIndent()
        )
        val groups = parsePlanGroups(json)
        assertEquals(2, groups.size)
        assertTrue(groups[0].current)
        assertEquals("2026-11-20#002", groups[0].ref)
        assertEquals("Planning", groups[0].label)
        assertEquals(2, groups[0].plans.size)
        assertFalse(groups[1].current)
        assertNull(groups[1].ref)

        val dispatched = groups[0].plans[0]
        assertEquals("2026-11-20-002/scroll-fix.md", dispatched.name)
        assertEquals("docs/plans/2026-11-20-002/scroll-fix.md", dispatched.path)
        assertEquals("done", dispatched.dispatchState)
        assertTrue(dispatched.dispatchDone)
        assertEquals("scroll-fix.md", dispatched.fileName)
        assertEquals("2026-11-20 15:04", dispatched.modifiedShort)

        val fresh = groups[0].plans[1]
        assertNull(fresh.dispatchState)
        assertFalse(fresh.dispatchDone)
    }

    @Test fun planGroupsEmptyWhenAbsent() {
        assertTrue(parsePlanGroups(JSONObject("{}")).isEmpty())
    }

    @Test fun ownPlanGroupMatchesShownConversation() {
        val own = PlanGroup(label = "mine", current = false, ref = "r1", plans = emptyList())
        val server = PlanGroup(label = "server", current = true, ref = "r2", plans = emptyList())
        val orphan = PlanGroup(label = "loose", current = true, ref = null, plans = emptyList())
        val unscoped = PlanGroup(label = "unscoped", current = false, ref = null, plans = emptyList())

        // Coupled, the shown conversation is the server-current one: `current`
        // marks it, and ownerless groups still count as a fallback.
        assertTrue(isOwnPlanGroup(server, "r2", decoupled = false))
        assertTrue(isOwnPlanGroup(orphan, "r2", decoupled = false))
        assertFalse(isOwnPlanGroup(own, "r2", decoupled = false))
        assertFalse(isOwnPlanGroup(unscoped, "r2", decoupled = false))

        // Decoupled, only the owner ref counts — `current` names somebody else.
        assertTrue(isOwnPlanGroup(own, "r1", decoupled = true))
        assertFalse(isOwnPlanGroup(server, "r1", decoupled = true))
        assertFalse(isOwnPlanGroup(orphan, "r1", decoupled = true))
        assertFalse(isOwnPlanGroup(unscoped, "r1", decoupled = true))

        // A null shown ref owns nothing — unscoped groups never match it.
        assertFalse(isOwnPlanGroup(unscoped, null, decoupled = true))
        assertFalse(isOwnPlanGroup(unscoped, null, decoupled = false))
        assertTrue(isOwnPlanGroup(orphan, null, decoupled = false))
    }

    @Test fun backendsParseEnabledAndDefault() {
        val backends = parseBackends(
            JSONObject("""{"enabled": ["claude", "devin"], "default": "devin"}""")
        )
        assertEquals(listOf("claude", "devin"), backends.enabled)
        assertEquals("devin", backends.default)
    }

    @Test fun backendsTolerateMissingFields() {
        val backends = parseBackends(JSONObject("{}"))
        assertTrue(backends.enabled.isEmpty())
        assertNull(backends.default)
    }

    @Test fun modelsParsePerBackend() {
        val models = parseAgentModels(
            JSONObject(
                """
                {"models": {
                  "devin": {"models": [{"value": "swe-1.5", "name": "SWE 1.5"}, {"value": "gpt-5"}],
                            "default": "swe-1.5", "live_switch": true},
                  "claude": {"models": [], "default": null, "live_switch": false, "error": "unreachable"}
                }}
                """.trimIndent()
            )
        )
        assertEquals(setOf("devin", "claude"), models.keys)
        val devin = models.getValue("devin")
        assertEquals(listOf(AgentModel("swe-1.5", "SWE 1.5"), AgentModel("gpt-5", "gpt-5")), devin.models)
        assertEquals("swe-1.5", devin.default)
        assertTrue(devin.liveSwitch)
        assertNull(devin.error)
        assertEquals("SWE 1.5", devin.label("swe-1.5"))
        assertEquals("unknown", devin.label("unknown"))
        val claude = models.getValue("claude")
        assertTrue(claude.models.isEmpty())
        assertNull(claude.default)
        assertFalse(claude.liveSwitch)
        assertEquals("unreachable", claude.error)
    }

    @Test fun modelsEmptyWhenAbsent() {
        assertTrue(parseAgentModels(JSONObject("{}")).isEmpty())
    }

    @Test fun secretaryModelsParseAgentCatalog() {
        val parsed = parseSecretaryModels(
            JSONObject(
                """
                {
                  "models": [{"value": "sonnet", "name": "Sonnet"}, {"value": "opus"}],
                  "default": "sonnet",
                  "live_switch": true,
                  "agent": "claude",
                  "agents": ["devin", "claude"],
                  "default_agent": "devin",
                  "default_model": null
                }
                """.trimIndent()
            )
        )
        assertEquals("claude", parsed.agent)
        assertEquals(listOf(AgentModel("sonnet", "Sonnet"), AgentModel("opus", "opus")), parsed.models)
        assertEquals("sonnet", parsed.default)
        assertEquals(listOf("devin", "claude"), parsed.agents)
        assertEquals("devin", parsed.defaultAgent)
        assertNull(parsed.defaultModel)
        assertNull(parsed.error)
        assertEquals("Sonnet", parsed.label("sonnet"))
        assertEquals("unknown", parsed.label("unknown"))
    }

    @Test fun secretaryModelsTolerateMissingFields() {
        val parsed = parseSecretaryModels(JSONObject("{}"))
        assertEquals("", parsed.agent)
        assertTrue(parsed.models.isEmpty())
        assertNull(parsed.default)
        assertTrue(parsed.agents.isEmpty())
        assertNull(parsed.defaultAgent)
        assertNull(parsed.defaultModel)
    }

    @Test fun newConversationBodyOmitsUnsetKeys() {
        assertFalse(newConversationBody(null, null).keys().hasNext())
        assertFalse(newConversationBody(" ", "").keys().hasNext())

        val agentOnly = newConversationBody("claude", null)
        assertEquals("claude", agentOnly.getString("agent"))
        assertFalse(agentOnly.has("model"))

        val full = newConversationBody("devin", "swe-1.5")
        assertEquals("devin", full.getString("agent"))
        assertEquals("swe-1.5", full.getString("model"))
    }

    @Test fun newConversationBodySendsActivateOnlyWhenFalse() {
        // The coupled default stays the bare body an older director knows.
        assertFalse(newConversationBody(null, null, activate = true).has("activate"))
        val detached = newConversationBody("devin", null, activate = false)
        assertFalse(detached.getBoolean("activate"))
        assertEquals("devin", detached.getString("agent"))
        assertFalse(detached.has("model"))
    }

    @Test fun newConversationRefParses() {
        assertEquals(
            "2026-11-28#003",
            parseNewConversationRef(JSONObject("""{"ref":"2026-11-28#003","title":null,"agent":"devin"}""")),
        )
        assertNull(parseNewConversationRef(JSONObject("{}")))
        assertNull(parseNewConversationRef(JSONObject("""{"ref":null}""")))
    }

    @Test fun dispatchBodyCarriesModelOnlyWhenSet() {
        val bare = dispatchBody("docs/plans/a.md", null, null, null)
        assertEquals("docs/plans/a.md", bare.getString("plan_path"))
        assertFalse(bare.has("project"))
        assertFalse(bare.has("agent"))
        assertFalse(bare.has("model"))
        assertFalse(dispatchBody("p.md", "proj", "devin", "").has("model"))

        val full = dispatchBody("p.md", "proj", "devin", "swe-1.5")
        assertEquals("proj", full.getString("project"))
        assertEquals("devin", full.getString("agent"))
        assertEquals("swe-1.5", full.getString("model"))
    }

    @Test fun dispatchErrorReadsDetailShapes() {
        assertEquals(
            "model 'x' is not valid for devin",
            dispatchErrorMessage(
                400,
                """{"detail": {"error": "invalid_model", "agent": "devin", "model": "x",
                   "valid": ["a", "b"], "message": "model 'x' is not valid for devin"}}""",
            ),
        )
        assertEquals(
            "invalid model; valid: a, b",
            dispatchErrorMessage(400, """{"detail": {"error": "invalid_model", "valid": ["a", "b"]}}"""),
        )
        assertEquals("plan not found", dispatchErrorMessage(404, """{"detail": "plan not found"}"""))
        assertEquals("project_busy", dispatchErrorMessage(409, """{"detail": {"error": "project_busy"}}"""))
        // The session-merge gate refuses with {"code", "reason"}.
        assertEquals(
            "session is still running",
            dispatchErrorMessage(
                409,
                """{"detail": {"code": "session_busy", "reason": "session is still running"}}""",
            ),
        )
        assertEquals(
            "unknown_session",
            dispatchErrorMessage(404, """{"detail": {"code": "unknown_session"}}"""),
        )
        assertEquals("boom", dispatchErrorMessage(500, """{"error": "x", "message": "boom"}"""))
        assertEquals("HTTP 502", dispatchErrorMessage(502, "<html>"))
    }
}
