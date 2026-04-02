import axios from 'axios';

const API_BASE = 'http://localhost:8000/api';

export interface ChatRequestContext {
    userId?: string;
    patientId: string;
    encounterId?: string;
    actorRole?: 'patient' | 'clinician' | 'assistant' | 'system';
}

export interface ReportUploadContext {
    patientId: string;
    userId?: string;
    encounterId?: string;
}

export interface MemorySummary {
    memory?: string;
    text?: string;
    l0_summary?: string;
    l1_summary?: string;
    source_type?: string;
    metadata?: {
        source_type?: string;
        [key: string]: unknown;
    };
    [key: string]: unknown;
}

export interface ChatResponse {
    response: string;
    memories: MemorySummary[];
}

export const chatWithAgent = async (
    message: string,
    context: ChatRequestContext,
): Promise<ChatResponse> => {
    try {
        const response = await axios.post<ChatResponse>(`${API_BASE}/chat`, {
            message,
            user_id: context.userId ?? 'user1',
            metadata: {
                patient_id: context.patientId,
                encounter_id: context.encounterId,
                actor_role: context.actorRole ?? 'clinician',
            },
        });
        return response.data;
    } catch (error) {
        console.error("Chat error:", error);
        throw error;
    }
};

export const uploadReport = async (
    text: string,
    context: ReportUploadContext,
) => {
    try {
        const response = await axios.post(`${API_BASE}/upload_report`, {
            report_text: text,
            patient_id: context.patientId,
            user_id: context.userId ?? 'user1',
            encounter_id: context.encounterId,
        });
        return response.data;
    } catch (error) {
        console.error("Upload error:", error);
        throw error;
    }
};
