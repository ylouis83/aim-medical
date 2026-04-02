import type { ReactElement } from 'react'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, test, vi } from 'vitest'

import App from './App'
import { chatWithAgent, uploadReport } from './api'

vi.mock('./api', () => ({
  chatWithAgent: vi.fn(),
  uploadReport: vi.fn(),
}))

const mockedChatWithAgent = vi.mocked(chatWithAgent)
const mockedUploadReport = vi.mocked(uploadReport)

const AppWithConfig = App as unknown as (props: {
  initialPatient: {
    id: string
    displayName: string
    department: string
    encounterId?: string
  }
  currentUserId: string
}) => ReactElement

describe('App patient context', () => {
  beforeEach(() => {
    mockedChatWithAgent.mockReset()
    mockedUploadReport.mockReset()
    mockedChatWithAgent.mockResolvedValue({
      response: 'ok',
      memories: [],
    })
    mockedUploadReport.mockResolvedValue({
      status: 'success',
      data: { document_id: 'doc_1', observations: 1 },
    })
  })

  test('chat sends the current patient context to the API', async () => {
    const user = userEvent.setup()
    render(
      <AppWithConfig
        initialPatient={{ id: 'patient_999', displayName: '患者 #999', department: '呼吸科' }}
        currentUserId="doctor_liu"
      />,
    )

    await user.type(
      screen.getByPlaceholderText('询问患者病史、症状，或上传化验报告...'),
      '最近在吃什么药？{Enter}',
    )

    await waitFor(() => {
      expect(mockedChatWithAgent).toHaveBeenCalledWith(
        '最近在吃什么药？',
        expect.objectContaining({
          userId: 'doctor_liu',
          patientId: 'patient_999',
          actorRole: 'clinician',
        }),
      )
    })
  })

  test('report upload uses the current patient instead of a hardcoded id', async () => {
    const user = userEvent.setup()
    render(
      <AppWithConfig
        initialPatient={{ id: 'patient_999', displayName: '患者 #999', department: '呼吸科' }}
        currentUserId="doctor_liu"
      />,
    )

    await user.click(screen.getAllByRole('button', { name: '导入新报告' })[0])
    await user.type(
      screen.getByPlaceholderText('在此粘贴报告内容 (例如: 血常规检查结果...)'),
      'Hemoglobin: 12.3 g/dL',
    )
    await user.click(screen.getByRole('button', { name: '分析并保存' }))

    await waitFor(() => {
      expect(mockedUploadReport).toHaveBeenCalledWith(
        'Hemoglobin: 12.3 g/dL',
        expect.objectContaining({
          userId: 'doctor_liu',
          patientId: 'patient_999',
        }),
      )
    })
  })
})
