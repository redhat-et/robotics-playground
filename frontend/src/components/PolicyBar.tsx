import React, { useState, useEffect } from 'react';
import {
  Button,
  Flex,
  FlexItem,
  FormSelect,
  FormSelectOption,
  Label,
  Spinner,
} from '@patternfly/react-core';
import { BarsIcon } from '@patternfly/react-icons';
import { API_BASE } from '../utils/apiBase';

interface Model {
  id: string;
  name: string;
  type: string;
  availability?: string;
}

interface PolicyBarProps {
  isSidebarOpen: boolean;
  onToggleSidebar: () => void;
  selectedModel: string;
  onSelectModel: (modelId: string) => void;
  policyStatus: string;
  policyError: string;
}

const POLICY_LABELS: Record<string, { text: string; color: 'grey' | 'green' | 'orange' | 'red' }> = {
  disconnected: { text: 'Not connected', color: 'grey' },
  connecting: { text: 'Connecting…', color: 'orange' },
  connected: { text: 'Connected', color: 'green' },
};

const POLICY_ERROR_LABELS: Record<string, { text: string; color: 'grey' | 'green' | 'orange' | 'red' }> = {
  server_not_found: { text: 'Server not found', color: 'red' },
  server_starting: { text: 'Server starting…', color: 'orange' },
  server_not_responding: { text: 'Server not responding', color: 'red' },
  connection_failed: { text: 'Connection failed', color: 'red' },
  policy_unavailable: { text: 'Policy unavailable', color: 'red' },
};

const AVAILABILITY_LABELS: Record<string, string> = {
  starting: 'Starting',
  scaled_to_zero: 'Scaled to zero',
  incompatible: 'Incompatible',
  revision_unknown: 'Revision unknown',
};
const CATALOG_REFRESH_MS = 5000;
const CATALOG_REQUEST_TIMEOUT_MS = 10000;

// Forwards session abort to one in-flight catalog request and returns its cleanup.
// The listener and timer are removed in the refresh `finally`, including after a
// timeout or unmount abort, so neither outlives the request.
const linkRequestAbort = (session: AbortSignal) => {
  const request = new AbortController();
  const forward = () => request.abort();
  session.addEventListener('abort', forward);
  return {
    signal: request.signal,
    abort: () => request.abort(),
    unlink: () => session.removeEventListener('abort', forward),
  };
};

const PolicyBar: React.FC<PolicyBarProps> = ({ isSidebarOpen, onToggleSidebar, selectedModel, onSelectModel, policyStatus, policyError }) => {
  const [models, setModels] = useState<Model[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    let loaded = false;
    let timer: ReturnType<typeof setInterval> | undefined;
    const stopPolling = () => {
      if (timer !== undefined) clearInterval(timer);
      timer = undefined;
    };
    const refresh = async () => {
      if (pending) return;
      pending = true;
      // Each request gets its own timeout so one stalled fetch cannot block
      // later refreshes; it is also aborted when the component unmounts.
      const { signal, abort, unlink } = linkRequestAbort(controller.signal);
      const timeout = setTimeout(abort, CATALOG_REQUEST_TIMEOUT_MS);
      try {
        const response = await fetch(`${API_BASE}/api/models?type=robotics`, { signal });
        if (response.status === 401 || response.status === 403) {
          // Workspace access is gone; retrying will not help until reload.
          stopPolling();
          return;
        }
        if (!response.ok) throw new Error('Policy catalog unavailable');
        const data = await response.json();
        if (controller.signal.aborted) return;
        loaded = true;
        setModels(data.models ?? []);
        if (!data.refreshMs) stopPolling();
      } catch {
        // Keep the last good catalog; only an initial failure starts empty.
        if (!controller.signal.aborted && !loaded) setModels([]);
      } finally {
        clearTimeout(timeout);
        unlink();
        pending = false;
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    timer = setInterval(() => { void refresh(); }, CATALOG_REFRESH_MS);
    void refresh();
    return () => {
      controller.abort();
      stopPolling();
    };
  }, []);

  const policyLabel = policyStatus === 'error' && policyError
    ? POLICY_ERROR_LABELS[policyError] ?? POLICY_ERROR_LABELS.connection_failed
    : POLICY_LABELS[policyStatus] ?? POLICY_LABELS.disconnected;

  return (
    <Flex
      justifyContent={{ default: 'justifyContentSpaceBetween' }}
      alignItems={{ default: 'alignItemsCenter' }}
      className="policy-bar"
    >
      <Flex alignItems={{ default: 'alignItemsCenter' }}>
        <FlexItem>
          <Button
            variant="plain"
            aria-label="Toggle sidebar"
            aria-expanded={isSidebarOpen}
            onClick={onToggleSidebar}
            icon={<BarsIcon />}
          />
        </FlexItem>
        <FlexItem>Policy:</FlexItem>
        <FlexItem>
          {loading ? (
            <Spinner size="md" aria-label="Loading models" />
          ) : (
            <FormSelect
              id="policy-select"
              value={models.some((model) => model.id === selectedModel) ? selectedModel : ''}
              onChange={(_event, value) => {
                if (!value || models.some((model) => model.id === value && !model.availability)) {
                  onSelectModel(value);
                }
              }}
              aria-label="Select policy"
              isDisabled={models.length === 0}
            >
              <FormSelectOption key="none" value="" label="— Select model —" />
              {models.map((model) => (
                <FormSelectOption
                  key={model.id}
                  value={model.id}
                  label={model.availability
                    ? `${model.name} (${AVAILABILITY_LABELS[model.availability] ?? 'Unavailable'})`
                    : model.name}
                  isDisabled={Boolean(model.availability)}
                />
              ))}
            </FormSelect>
          )}
        </FlexItem>
        <FlexItem>
          <Label color={policyLabel.color}>{policyLabel.text}</Label>
        </FlexItem>
      </Flex>
      <FlexItem>
        <Button variant="secondary">Split</Button>
      </FlexItem>
    </Flex>
  );
};

export default PolicyBar;
