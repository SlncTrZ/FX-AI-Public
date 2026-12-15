import {OwnerErrorNotice} from "./OwnerErrorNotice";

export function AiPanelError({error, message}: {error: unknown; message: string}) {
 return <OwnerErrorNotice error={error} fallback={message}/>;
}
