import { Suspense, lazy } from "react";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import AppErrorBoundary from "./components/ErrorBoundary";
import PageLoader from "./components/PageLoader";
import ProtectedRoute from "./components/ProtectedRoute";
import Login from "./pages/auth/Login";

const Signup = lazy(() => import("./pages/auth/Signup"));
const PasswordReset = lazy(() => import("./pages/auth/PasswordReset"));

const StudentDashboard = lazy(() => import("./pages/student/StudentDashboard"));
const HomeworkUpload = lazy(() => import("./pages/student/HomeworkUpload"));
const DoubtForum = lazy(() => import("./pages/student/DoubtForum"));
const StudyMaterials = lazy(() => import("./pages/student/StudyMaterials"));
const SelfEvaluation = lazy(() => import("./pages/student/SelfEvaluation"));
const StudentLiveExams = lazy(() => import("./pages/student/LiveExams"));

const TeacherDashboard = lazy(() => import("./pages/teacher/TeacherDashboard"));
const ProgressMonitoring = lazy(() => import("./pages/teacher/ProgressMonitoring"));
const AssignmentsGrading = lazy(() => import("./pages/teacher/AssignmentsGrading"));
const ExamResults = lazy(() => import("./pages/teacher/ExamResults"));
const TeacherLiveExams = lazy(() => import("./pages/teacher/LiveExams"));
const FlaggedStudents = lazy(() => import("./pages/teacher/FlaggedStudents"));
const TeacherStudyMaterials = lazy(() => import("./pages/teacher/StudyMaterials"));

const AdminDashboard = lazy(() => import("./pages/admin/AdminDashboard"));
const StudentRecords = lazy(() => import("./pages/admin/StudentRecords"));
const RiskAlerts = lazy(() => import("./pages/admin/RiskAlerts"));
const AcademicAnalysis = lazy(() => import("./pages/admin/AcademicAnalysis"));
const InstitutionalReports = lazy(() => import("./pages/admin/InstitutionalReports"));
const TimetableView = lazy(() => import("./pages/admin/TimetableView"));
const SalaryManagement = lazy(() => import("./pages/admin/SalaryManagement"));
const AdminAssistant = lazy(() => import("./pages/admin/AdminAssistant"));
const LlmUsage = lazy(() => import("./pages/admin/LlmUsage"));
const AgentTraces = lazy(() => import("./pages/admin/AgentTraces"));
const FinOpsDashboard = lazy(() => import("./pages/admin/FinOpsDashboard"));

const PlatformDashboard = lazy(() => import("./pages/platform-admin/PlatformDashboard"));
const InstitutionManagement = lazy(() => import("./pages/platform-admin/InstitutionManagement"));
const PlatformFinOps = lazy(() => import("./pages/platform-admin/PlatformFinOps"));

function App() {
  return (
    <AppErrorBoundary>
      <BrowserRouter>
        <Suspense fallback={<PageLoader />}>
          <Routes>
            <Route path="/" element={<Navigate to="/login" replace />} />
            <Route path="/login" element={<Login />} />
            <Route path="/signup" element={<Signup />} />
            <Route path="/password-reset" element={<PasswordReset />} />
            <Route
              path="/student/dashboard"
              element={
                <ProtectedRoute>
                  <StudentDashboard />
                </ProtectedRoute>
              }
            />
            <Route
              path="/student/homework"
              element={
                <ProtectedRoute>
                  <HomeworkUpload />
                </ProtectedRoute>
              }
            />
            <Route
              path="/student/doubts"
              element={
                <ProtectedRoute>
                  <DoubtForum />
                </ProtectedRoute>
              }
            />
            <Route
              path="/student/materials"
              element={
                <ProtectedRoute>
                  <StudyMaterials />
                </ProtectedRoute>
              }
            />
            <Route
              path="/student/self-eval"
              element={
                <ProtectedRoute>
                  <SelfEvaluation />
                </ProtectedRoute>
              }
            />
            <Route
              path="/student/live-exams"
              element={
                <ProtectedRoute>
                  <StudentLiveExams />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/dashboard"
              element={
                <ProtectedRoute>
                  <TeacherDashboard />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/progress"
              element={
                <ProtectedRoute>
                  <ProgressMonitoring />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/grading"
              element={
                <ProtectedRoute>
                  <AssignmentsGrading />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/exams"
              element={
                <ProtectedRoute>
                  <ExamResults />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/live-exams"
              element={
                <ProtectedRoute>
                  <TeacherLiveExams />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/materials"
              element={
                <ProtectedRoute>
                  <TeacherStudyMaterials />
                </ProtectedRoute>
              }
            />
            <Route
              path="/teacher/flagged"
              element={
                <ProtectedRoute>
                  <FlaggedStudents />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/dashboard"
              element={
                <ProtectedRoute>
                  <AdminDashboard />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/ai-assistant"
              element={
                <ProtectedRoute>
                  <AdminAssistant />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/llm-usage"
              element={
                <ProtectedRoute>
                  <LlmUsage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/finops"
              element={
                <ProtectedRoute>
                  <FinOpsDashboard />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/agent-traces"
              element={
                <ProtectedRoute>
                  <AgentTraces />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/students"
              element={
                <ProtectedRoute>
                  <StudentRecords />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/alerts"
              element={
                <ProtectedRoute>
                  <RiskAlerts />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/analysis"
              element={
                <ProtectedRoute>
                  <AcademicAnalysis />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/reports"
              element={
                <ProtectedRoute>
                  <InstitutionalReports />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/timetable"
              element={
                <ProtectedRoute>
                  <TimetableView />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin/salary"
              element={
                <ProtectedRoute>
                  <SalaryManagement />
                </ProtectedRoute>
              }
            />
            {/* Platform Admin Workstream Routes */}
            <Route
              path="/platform-admin/dashboard"
              element={
                <ProtectedRoute requirePlatformAdmin={true}>
                  <PlatformDashboard />
                </ProtectedRoute>
              }
            />
            <Route
              path="/platform-admin/institutions"
              element={
                <ProtectedRoute requirePlatformAdmin={true}>
                  <InstitutionManagement />
                </ProtectedRoute>
              }
            />
            <Route
              path="/platform-admin/finops"
              element={
                <ProtectedRoute requirePlatformAdmin={true}>
                  <PlatformFinOps />
                </ProtectedRoute>
              }
            />
          </Routes>
        </Suspense>
      </BrowserRouter>
    </AppErrorBoundary>
  );
}

export default App;
