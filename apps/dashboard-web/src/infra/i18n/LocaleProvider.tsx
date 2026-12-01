import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useSyncExternalStore,
  type PropsWithChildren,
} from "react";
import {
  getLocale,
  setLocale,
  subscribeLocale,
  synchronizeDocumentLocale,
  type Locale,
} from "@/infra/i18n/locale";

type LocaleState = Readonly<{
  locale: Locale;
  setLocale: (locale: Locale) => void;
}>;

const LocaleContext = createContext<LocaleState | null>(null);

export function LocaleProvider({ children }: PropsWithChildren) {
  const locale = useSyncExternalStore(subscribeLocale, getLocale, getLocale);
  useEffect(synchronizeDocumentLocale, [locale]);
  const state = useMemo<LocaleState>(() => ({ locale, setLocale }), [locale]);
  return <LocaleContext.Provider value={state}>{children}</LocaleContext.Provider>;
}

export function useLocale(): LocaleState {
  const state = useContext(LocaleContext);
  if (state === null) {
    throw new Error(
      "LocaleProvider.tsx/useLocale: locale state is unavailable because the consumer is outside LocaleProvider",
    );
  }
  return state;
}
