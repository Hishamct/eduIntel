import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { logout } from "../../api/auth";
import apiClient from "../../api/client";
import { Sidebar, StatusBadge, TopBar } from "../../components/ui";
import { WS_EVENT_TYPES } from "../../realtime/protocol";
import { useWebSocket } from "../../realtime/useWebSocket";

function formatClock(totalSeconds) {
  const safe = Math.max(0, Number(totalSeconds) || 0);
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function getExamBadge(status) {
  switch (status) {
    case "LIVE":
      return { variant: "on-track", label: "LIVE" };
    case "ENDED":
      return { variant: "needs-attention", label: "ENDED" };
    default:
      return { variant: "info", label: "DRAFT" };
  }
}

export default function TeacherLiveExams() {
  const navigate = useNavigate();
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(false);
  const [exams, setExams] = useState([]);
  const [selectedExam, setSelectedExam] = useState(null);
  const [monitorStats, setMonitorStats] = useState(null);
  const [title, setTitle] = useState("");
  const [subject, setSubject] = useState("PHYSICS");
  const [classSection, setClassSection] = useState("10-A");
  const [durationSeconds, setDurationSeconds] = useState(300);
  const [promptText, setPromptText] = useState("");
  const [optionsText, setOptionsText] = useState("Option A\nOption B\nOption C\nOption D");
  const [correctIndex, setCorrectIndex] = useState(0);
  const [feedback, setFeedback] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);

  const { isConnected: isWsConnected, sendEvent, subscribe } = useWebSocket();

  const loadExams = useCallback(async () => {
    try {
      const res = await apiClient.get("/exams/");
      const rows = Array.isArray(res.data) ? res.data : [];
      setExams(rows);
      if (rows.length > 0) {
        setSelectedExam((prev) => {
          const match = prev ? rows.find((item) => item.id === prev.id) : null;
          return match || rows[0];
        });
      }
    } catch {
      setFeedback("Unable to load live exams right now.");
    }
  }, []);

  const loadMonitor = useCallback(async (examId) => {
    if (!examId) return;
    try {
      const res = await apiClient.get(`/exams/${examId}/monitor`);
      setMonitorStats(res.data);
    } catch {
      // Ignore transient monitor fetch failures
    }
  }, []);

  useEffect(() => {
    let active = true;
    const initExams = async () => {
      try {
        const res = await apiClient.get("/exams/");
        if (!active) return;
        const rows = Array.isArray(res.data) ? res.data : [];
        setExams(rows);
        if (rows.length > 0) {
          setSelectedExam((prev) => {
            const match = prev ? rows.find((item) => item.id === prev.id) : null;
            return match || rows[0];
          });
        }
      } catch {
        if (active) setFeedback("Unable to load live exams right now.");
      }
    };
    initExams();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedExam?.id) return undefined;
    let active = true;
    const fetchMonitor = async () => {
      try {
        const res = await apiClient.get(`/exams/${selectedExam.id}/monitor`);
        if (active) setMonitorStats(res.data);
      } catch {
        // Ignore transient monitor fetch failures
      }
    };
    fetchMonitor();
    return () => {
      active = false;
    };
  }, [selectedExam?.id]);

  useEffect(() => {
    if (!isWsConnected || !selectedExam?.class_section) return undefined;
    sendEvent(WS_EVENT_TYPES.CLASSROOM_JOIN, {
      class_section: selectedExam.class_section,
    });
    return undefined;
  }, [isWsConnected, selectedExam?.class_section, sendEvent]);

  useEffect(() => {
    const unsubTick = subscribe(WS_EVENT_TYPES.EXAM_TICK, (envelope) => {
      const payload = envelope?.payload;
      if (!payload?.exam_id) return;
      const secs = Number(payload.seconds_remaining ?? 0);
      setExams((prev) =>
        prev.map((item) =>
          item.id === payload.exam_id ? { ...item, seconds_remaining: secs } : item
        )
      );
      setSelectedExam((prev) =>
        prev && prev.id === payload.exam_id ? { ...prev, seconds_remaining: secs } : prev
      );
      setMonitorStats((prev) =>
        prev && prev.id === payload.exam_id ? { ...prev, seconds_remaining: secs } : prev
      );
    });

    const unsubProgress = subscribe(WS_EVENT_TYPES.EXAM_PROGRESS, (envelope) => {
      const payload = envelope?.payload;
      if (!payload?.exam_id) return;
      setMonitorStats((prev) =>
        prev && prev.id === payload.exam_id
          ? {
              ...prev,
              total_submissions: Number(payload.submission_count ?? prev.total_submissions ?? 0),
              participant_count: Number(payload.participant_count ?? prev.participant_count ?? 0),
            }
          : prev
      );
    });

    const unsubEnded = subscribe(WS_EVENT_TYPES.EXAM_ENDED, (envelope) => {
      const payload = envelope?.payload;
      if (!payload?.exam_id) return;
      setExams((prev) =>
        prev.map((item) =>
          item.id === payload.exam_id
            ? { ...item, status: "ENDED", seconds_remaining: 0 }
            : item
        )
      );
      setSelectedExam((prev) =>
        prev && prev.id === payload.exam_id
          ? { ...prev, status: "ENDED", seconds_remaining: 0 }
          : prev
      );
      loadMonitor(payload.exam_id);
    });

    return () => {
      unsubTick();
      unsubProgress();
      unsubEnded();
    };
  }, [subscribe, loadMonitor]);

  const handleCreateExam = async (event) => {
    event.preventDefault();
    const options = optionsText
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
    if (!title.trim() || !promptText.trim() || options.length < 2) {
      setFeedback("Provide a title, question prompt, and at least 2 answer options.");
      return;
    }

    setIsSubmitting(true);
    setFeedback("");
    try {
      const res = await apiClient.post("/exams/", {
        title: title.trim(),
        subject: subject.trim(),
        class_section: classSection.trim(),
        duration_seconds: Number(durationSeconds),
        questions: [
          {
            prompt_text: promptText.trim(),
            options,
            correct_option_index: Math.min(Number(correctIndex) || 0, options.length - 1),
            marks: 1,
          },
        ],
      });
      setTitle("");
      setPromptText("");
      setFeedback("Draft exam created cleanly.");
      await loadExams();
      if (res.data) setSelectedExam(res.data);
    } catch {
      setFeedback("Failed to create exam. Check your class section assignment.");
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleStartExam = async (examId) => {
    setFeedback("");
    try {
      const res = await apiClient.post(`/exams/${examId}/start`);
      setSelectedExam(res.data);
      await loadExams();
      await loadMonitor(examId);
      setFeedback("Live exam launched and broadcast to students.");
    } catch {
      setFeedback("Could not start exam.");
    }
  };

  const handleEndExam = async (examId) => {
    setFeedback("");
    try {
      const res = await apiClient.post(`/exams/${examId}/end`);
      setSelectedExam(res.data);
      await loadExams();
      await loadMonitor(examId);
      setFeedback("Exam ended cleanly.");
    } catch {
      setFeedback("Could not end exam.");
    }
  };

  return (
    <div className="edu-layout-container">
      <Sidebar
        userRole="teacher"
        activeId="live-exams"
        logoText="EduIntel AI"
        roleText="Faculty Portal"
        isCollapsed={isSidebarCollapsed}
        onToggleCollapse={() => setIsSidebarCollapsed(!isSidebarCollapsed)}
        onSelect={(itemId) => {
          if (itemId !== "live-exams") navigate(`/teacher/${itemId}`);
        }}
      />

      <div className="edu-main-wrapper">
        <TopBar
          user={{ name: "Teacher Portal", role: "Live Exam Console" }}
          onProfileMenuSelect={(id) => {
            if (id === "logout") logout(navigate);
          }}
        />

        <main className="edu-page-content" style={{ padding: "24px" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "20px" }}>
            <div>
              <h1 style={{ margin: 0, fontSize: "24px", fontWeight: 700 }}>Live Examinations & Quizzes</h1>
              <p style={{ margin: "4px 0 0", color: "#475569", fontSize: "14px" }}>
                Server-authoritative timed assessments with live WebSocket delivery & progress monitoring
              </p>
            </div>
            <StatusBadge
              variant={isWsConnected ? "on-track" : "needs-attention"}
              label={isWsConnected ? "WS Connected" : "HTTP Sync Mode"}
            />
          </div>

          {feedback ? (
            <div role="status" style={{ padding: "10px 14px", borderRadius: "8px", background: "#EFF6FF", color: "#1E3A8A", marginBottom: "16px", fontSize: "13px" }}>
              {feedback}
            </div>
          ) : null}

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "20px" }}>
            <section className="edu-glass-card" style={{ padding: "20px" }}>
              <h2 style={{ marginTop: 0, fontSize: "16px" }}>Create Timed Quiz</h2>
              <form onSubmit={handleCreateExam} style={{ display: "grid", gap: "10px" }}>
                <input
                  aria-label="Exam Title"
                  placeholder="Exam Title (e.g. Wave Optics Pop Quiz)"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  className="edu-input"
                />
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "8px" }}>
                  <input
                    aria-label="Subject"
                    placeholder="Subject"
                    value={subject}
                    onChange={(e) => setSubject(e.target.value)}
                    className="edu-input"
                  />
                  <input
                    aria-label="Class Section"
                    placeholder="10-A"
                    value={classSection}
                    onChange={(e) => setClassSection(e.target.value)}
                    className="edu-input"
                  />
                  <input
                    aria-label="Duration Seconds"
                    type="number"
                    min={30}
                    max={14400}
                    value={durationSeconds}
                    onChange={(e) => setDurationSeconds(e.target.value)}
                    className="edu-input"
                  />
                </div>
                <textarea
                  aria-label="Question Prompt"
                  rows={2}
                  placeholder="Question 1 prompt..."
                  value={promptText}
                  onChange={(e) => setPromptText(e.target.value)}
                  className="edu-input"
                />
                <textarea
                  aria-label="Question Options"
                  rows={4}
                  placeholder="One option per line"
                  value={optionsText}
                  onChange={(e) => setOptionsText(e.target.value)}
                  className="edu-input"
                />
                <label style={{ fontSize: "13px", color: "#334155" }}>
                  Correct Option Index (0-based):
                  <input
                    aria-label="Correct Option Index"
                    type="number"
                    min={0}
                    max={5}
                    value={correctIndex}
                    onChange={(e) => setCorrectIndex(e.target.value)}
                    className="edu-input"
                    style={{ marginLeft: "8px", width: "80px" }}
                  />
                </label>
                <button type="submit" disabled={isSubmitting} className="edu-btn edu-btn-primary">
                  {isSubmitting ? "Creating..." : "Create Draft Exam"}
                </button>
              </form>
            </section>

            <section className="edu-glass-card" style={{ padding: "20px" }}>
              <h2 style={{ marginTop: 0, fontSize: "16px" }}>Live Control & Submissions Monitor</h2>
              {selectedExam ? (
                <div>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "12px" }}>
                    <div>
                      <strong>{selectedExam.title}</strong> ({selectedExam.class_section})
                    </div>
                    <StatusBadge
                      variant={getExamBadge(selectedExam.status).variant}
                      label={getExamBadge(selectedExam.status).label}
                    />
                  </div>
                  <div style={{ fontSize: "20px", fontWeight: 700, marginBottom: "12px" }} data-testid="teacher-exam-timer">
                    Remaining: {formatClock(selectedExam.seconds_remaining)}
                  </div>
                  {monitorStats ? (
                    <div style={{ fontSize: "14px", color: "#334155", marginBottom: "12px" }}>
                      Participants: <strong>{monitorStats.participant_count}</strong> | Total Submissions:{" "}
                      <strong>{monitorStats.total_submissions}</strong>
                    </div>
                  ) : null}
                  <div style={{ display: "flex", gap: "10px" }}>
                    {selectedExam.status === "DRAFT" ? (
                      <button type="button" onClick={() => handleStartExam(selectedExam.id)} className="edu-btn edu-btn-primary">
                        Launch Live Exam
                      </button>
                    ) : null}
                    {selectedExam.status === "LIVE" ? (
                      <button type="button" onClick={() => handleEndExam(selectedExam.id)} className="edu-btn">
                        End Exam Now
                      </button>
                    ) : null}
                  </div>
                </div>
              ) : (
                <p style={{ color: "#64748B", fontSize: "14px" }}>No exams yet. Create one to launch.</p>
              )}

              <ul style={{ listStyle: "none", padding: 0, marginTop: "16px", display: "grid", gap: "8px" }}>
                {exams.map((ex) => (
                  <li key={ex.id}>
                    <button
                      type="button"
                      onClick={() => setSelectedExam(ex)}
                      style={{
                        width: "100%",
                        textAlign: "left",
                        padding: "10px 12px",
                        borderRadius: "8px",
                        border: selectedExam?.id === ex.id ? "2px solid #2563EB" : "1px solid #CBD5E1",
                        background: "#FFFFFF",
                        cursor: "pointer",
                        display: "flex",
                        justifyContent: "space-between",
                      }}
                    >
                      <span>{ex.title} ({ex.class_section})</span>
                      <span>{ex.status}</span>
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          </div>
        </main>
      </div>
    </div>
  );
}
