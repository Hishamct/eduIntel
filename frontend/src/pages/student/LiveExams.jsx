import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { logout } from "../../api/auth";
import apiClient from "../../api/client";
import PortalAssistantWidget from "../../components/PortalAssistantWidget";
import { Sidebar, StatusBadge, TopBar } from "../../components/ui";
import { WS_EVENT_TYPES } from "../../realtime/protocol";
import { useWebSocket } from "../../realtime/useWebSocket";

function formatClock(totalSeconds) {
  const safe = Math.max(0, Number(totalSeconds) || 0);
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export default function StudentLiveExams() {
  const navigate = useNavigate();
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(false);
  const [exams, setExams] = useState([]);
  const [activeExam, setActiveExam] = useState(null);
  const [secondsLeft, setSecondsLeft] = useState(0);
  const [receiptsByQuestion, setReceiptsByQuestion] = useState({});
  const [notice, setNotice] = useState("");

  const { isConnected: isWsConnected, sendEvent, subscribe } = useWebSocket();

  const applyExamState = useCallback((state) => {
    if (!state) return;
    setActiveExam(state);
    setSecondsLeft(Number(state.seconds_remaining ?? 0));
    const map = {};
    for (const r of state.my_submissions || []) {
      map[String(r.question_id)] = r;
    }
    setReceiptsByQuestion(map);
  }, []);

  const loadExamDetail = useCallback(
    async (examId) => {
      if (!examId) return;
      try {
        const res = await apiClient.get(`/exams/${examId}`);
        applyExamState(res.data);
      } catch {
        setNotice("Unable to synchronize exam details.");
      }
    },
    [applyExamState]
  );

  const loadExamList = useCallback(async () => {
    try {
      const res = await apiClient.get("/exams/");
      const rows = Array.isArray(res.data) ? res.data : [];
      setExams(rows);
      if (rows.length > 0) {
        const preferred = rows.find((item) => item.status === "LIVE") || rows[0];
        await loadExamDetail(preferred.id);
      }
    } catch {
      setNotice("No active exams available yet.");
    }
  }, [loadExamDetail]);

  useEffect(() => {
    let active = true;
    const initLoad = async () => {
      try {
        const res = await apiClient.get("/exams/");
        if (!active) return;
        const rows = Array.isArray(res.data) ? res.data : [];
        setExams(rows);
        if (rows.length > 0) {
          const preferred = rows.find((item) => item.status === "LIVE") || rows[0];
          const detailRes = await apiClient.get(`/exams/${preferred.id}`);
          if (active) applyExamState(detailRes.data);
        }
      } catch {
        if (active) setNotice("No active exams available yet.");
      }
    };
    initLoad();
    return () => {
      active = false;
    };
  }, [applyExamState]);

  // Join classroom room & request authoritative exam.sync upon WS connect/reconnect
  useEffect(() => {
    if (!isWsConnected || !activeExam?.class_section) return undefined;
    sendEvent(WS_EVENT_TYPES.CLASSROOM_JOIN, {
      class_section: activeExam.class_section,
    });
    if (activeExam?.id) {
      sendEvent(WS_EVENT_TYPES.EXAM_SYNC, { exam_id: activeExam.id });
    }
    return undefined;
  }, [isWsConnected, activeExam?.class_section, activeExam?.id, sendEvent]);

  // Visual 1-second local countdown between authoritative server exam.tick frames
  useEffect(() => {
    if (activeExam?.status !== "LIVE" || secondsLeft <= 0) return undefined;
    const timer = setInterval(() => {
      setSecondsLeft((prev) => (prev > 0 ? prev - 1 : 0));
    }, 1000);
    return () => clearInterval(timer);
  }, [activeExam?.status, secondsLeft]);

  useEffect(() => {
    const unsubStarted = subscribe(WS_EVENT_TYPES.EXAM_STARTED, () => {
      loadExamList();
    });

    const unsubQuestion = subscribe(WS_EVENT_TYPES.EXAM_QUESTION, (envelope) => {
      const p = envelope?.payload;
      if (!p?.exam_id || !p?.question_id) return;
      setActiveExam((prev) => {
        if (!prev || prev.id !== p.exam_id) return prev;
        const existing = Array.isArray(prev.questions) ? prev.questions : [];
        if (existing.some((q) => String(q.id) === String(p.question_id))) return prev;
        return {
          ...prev,
          questions: [
            ...existing,
            {
              id: p.question_id,
              question_order: p.question_order,
              prompt_text: p.prompt_text,
              options: p.options,
              marks: p.marks,
              correct_option_index: null,
            },
          ],
        };
      });
    });

    const unsubTick = subscribe(WS_EVENT_TYPES.EXAM_TICK, (envelope) => {
      const p = envelope?.payload;
      if (!p?.exam_id) return;
      if (activeExam?.id === p.exam_id) {
        setSecondsLeft(Math.max(0, Number(p.seconds_remaining ?? 0)));
      }
    });

    const unsubReceipt = subscribe(WS_EVENT_TYPES.EXAM_RECEIPT, (envelope) => {
      const p = envelope?.payload;
      if (!p?.question_id) return;
      setReceiptsByQuestion((prev) => ({
        ...prev,
        [String(p.question_id)]: p,
      }));
      if (p.status === "ACCEPTED") {
        setNotice("Answer saved cleanly with server receipt.");
      } else if (p.status === "DUPLICATE_REJECTED") {
        setNotice("Original answer already locked for this question.");
      }
    });

    const unsubEnded = subscribe(WS_EVENT_TYPES.EXAM_ENDED, (envelope) => {
      const p = envelope?.payload;
      if (!p?.exam_id) return;
      setSecondsLeft(0);
      setActiveExam((prev) =>
        prev && prev.id === p.exam_id
          ? {
              ...prev,
              status: "ENDED",
              seconds_remaining: 0,
              questions: Array.isArray(p.questions) ? p.questions : prev.questions,
            }
          : prev
      );
      loadExamDetail(p.exam_id);
      setNotice("Exam ended. Final answers locked and results revealed.");
    });

    const unsubState = subscribe(WS_EVENT_TYPES.EXAM_STATE, (envelope) => {
      if (envelope?.payload) applyExamState(envelope.payload);
    });

    const unsubErr = subscribe(WS_EVENT_TYPES.SYSTEM_ERROR, (envelope) => {
      const detail = envelope?.payload?.detail;
      if (detail) setNotice(String(detail));
    });

    return () => {
      unsubStarted();
      unsubQuestion();
      unsubTick();
      unsubReceipt();
      unsubEnded();
      unsubState();
      unsubErr();
    };
  }, [subscribe, activeExam?.id, applyExamState, loadExamList, loadExamDetail]);

  const handleSelectAnswer = async (questionId, optionIdx) => {
    if (!activeExam || activeExam.status !== "LIVE" || secondsLeft <= 0) return;
    if (receiptsByQuestion[String(questionId)]) return;

    const clientSubId = `${String(activeExam.id).replace(/-/g, "")}${String(questionId).replace(
      /-/g,
      ""
    )}`.slice(0, 64);

    if (isWsConnected) {
      const queued = sendEvent(WS_EVENT_TYPES.EXAM_SUBMIT, {
        exam_id: activeExam.id,
        question_id: questionId,
        selected_option_index: optionIdx,
        client_submission_id: clientSubId,
      });
      if (queued) return;
    }

    try {
      const res = await apiClient.post(`/exams/${activeExam.id}/submit`, {
        question_id: questionId,
        selected_option_index: optionIdx,
        client_submission_id: clientSubId,
      });
      setReceiptsByQuestion((prev) => ({
        ...prev,
        [String(questionId)]: res.data,
      }));
      setNotice("Answer saved via HTTP fallback.");
    } catch {
      setNotice("Submission rejected: exam window closed or duplicate answer.");
      loadExamDetail(activeExam.id);
    }
  };

  return (
    <div className="edu-layout-container">
      <Sidebar
        userRole="student"
        activeId="live-exams"
        logoText="EduIntel AI"
        roleText="Student Portal"
        isCollapsed={isSidebarCollapsed}
        onToggleCollapse={() => setIsSidebarCollapsed(!isSidebarCollapsed)}
        onSelect={(itemId) => {
          if (itemId !== "live-exams") navigate(`/student/${itemId}`);
        }}
      />

      <div className="edu-main-wrapper">
        <TopBar
          user={{ name: "Student Portal", role: "Live Exam Hall" }}
          onProfileMenuSelect={(id) => {
            if (id === "logout") logout(navigate);
          }}
        />

        <main className="edu-page-content" style={{ padding: "24px" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "20px" }}>
            <div>
              <h1 style={{ margin: 0, fontSize: "24px", fontWeight: 700 }}>Live Examinations</h1>
              <p style={{ margin: "4px 0 0", color: "#475569", fontSize: "14px" }}>
                Real-time timed quizzes with locked submission receipts
              </p>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
              <span data-testid="student-exam-timer" style={{ fontSize: "18px", fontWeight: 700 }}>
                {formatClock(secondsLeft)}
              </span>
              <StatusBadge
                variant={isWsConnected ? "on-track" : "info"}
                label={isWsConnected ? "Live Sync" : "HTTP Fallback"}
              />
            </div>
          </div>

          {notice ? (
            <div role="status" style={{ padding: "10px 14px", borderRadius: "8px", background: "#ECFDF5", color: "#065F46", marginBottom: "16px", fontSize: "13px" }}>
              {notice}
            </div>
          ) : null}

          {exams.length > 1 ? (
            <div style={{ display: "flex", gap: "8px", marginBottom: "16px", flexWrap: "wrap" }}>
              {exams.map((ex) => (
                <button
                  key={ex.id}
                  type="button"
                  onClick={() => loadExamDetail(ex.id)}
                  className="edu-btn"
                >
                  {ex.title} ({ex.status})
                </button>
              ))}
            </div>
          ) : null}

          {activeExam ? (
            <section className="edu-glass-card" style={{ padding: "20px" }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "16px" }}>
                <div>
                  <h2 style={{ margin: 0, fontSize: "18px" }}>{activeExam.title}</h2>
                  <div style={{ fontSize: "13px", color: "#64748B" }}>
                    {activeExam.subject} • Section {activeExam.class_section}
                  </div>
                </div>
                <StatusBadge
                  variant={activeExam.status === "LIVE" ? "on-track" : "needs-attention"}
                  label={activeExam.status}
                />
              </div>

              {activeExam.status === "ENDED" && activeExam.earned_marks !== null && activeExam.earned_marks !== undefined ? (
                <div style={{ padding: "10px 14px", borderRadius: "8px", background: "#EFF6FF", marginBottom: "16px", fontWeight: 600 }}>
                  Final Score: {activeExam.earned_marks} / {activeExam.total_marks}
                </div>
              ) : null}

              <div style={{ display: "grid", gap: "16px" }}>
                {(activeExam.questions || []).map((q) => {
                  const receipt = receiptsByQuestion[String(q.id)];
                  const isLocked =
                    Boolean(receipt) || activeExam.status !== "LIVE" || secondsLeft <= 0;

                  return (
                    <article key={q.id} style={{ padding: "14px", borderRadius: "10px", border: "1px solid #E2E8F0", background: "#FFFFFF" }}>
                      <div style={{ display: "flex", justifyContent: "space-between", marginBottom: "10px" }}>
                        <strong>
                          Q{q.question_order}. {q.prompt_text}
                        </strong>
                        {receipt ? (
                          <StatusBadge variant="on-track" label="Saved Receipt" />
                        ) : null}
                      </div>

                      <div style={{ display: "grid", gap: "8px" }}>
                        {(q.options || []).map((optText, idx) => {
                          const isChosen =
                            receipt && Number(receipt.selected_option_index) === idx;
                          return (
                            <button
                              key={`${q.id}-${idx}`}
                              type="button"
                              disabled={isLocked}
                              onClick={() => handleSelectAnswer(q.id, idx)}
                              style={{
                                textAlign: "left",
                                padding: "10px 12px",
                                borderRadius: "8px",
                                border: isChosen ? "2px solid #059669" : "1px solid #CBD5E1",
                                background: isChosen ? "#ECFDF5" : "#F8FAFC",
                                cursor: isLocked ? "not-allowed" : "pointer",
                              }}
                            >
                              {optText}
                            </button>
                          );
                        })}
                      </div>
                    </article>
                  );
                })}
              </div>
            </section>
          ) : (
            <p style={{ color: "#64748B" }}>No live or completed exams assigned to your class yet.</p>
          )}
        </main>
      </div>
      <PortalAssistantWidget />
    </div>
  );
}
