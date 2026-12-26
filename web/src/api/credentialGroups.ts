import { ApiError, request } from "./client";
import type { CredentialGroup, CredentialGroupsResponse, Provider } from "./types";

export async function listCredentialGroups(signal?: AbortSignal): Promise<CredentialGroupsResponse> {
  const result = await request<CredentialGroupsResponse>("/api/credential-groups", { signal });
  if (!Array.isArray(result?.groups)) throw new ApiError(200, "invalid_response", "账号分组列表格式无效");
  return result;
}

export function createCredentialGroup(payload: {
  provider: Provider; name: string; credential_ids: string[];
}): Promise<CredentialGroup> {
  return request("/api/credential-groups", { method: "POST", body: JSON.stringify(payload) });
}

export function updateCredentialGroup(id: string, payload: {
  name?: string; credential_ids?: string[]; expected_updated_at?: number;
}): Promise<CredentialGroup> {
  return request(`/api/credential-groups/${encodeURIComponent(id)}`, {
    method: "PUT", body: JSON.stringify(payload),
  });
}

export function moveCredentialToGroup(
  id: string, groupId: string | null, expectedGroupIds: string[], signal?: AbortSignal,
): Promise<{ ok: boolean }> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("操作已取消", "AbortError"));
  return request(`/api/credentials/${encodeURIComponent(id)}/group`, {
    method: "PUT", body: JSON.stringify({ group_id: groupId, expected_group_ids: expectedGroupIds }),
    ...(signal ? { signal } : {}),
  });
}

export function deleteCredentialGroup(id: string): Promise<{ ok: boolean }> {
  return request(`/api/credential-groups/${encodeURIComponent(id)}`, { method: "DELETE" });
}
