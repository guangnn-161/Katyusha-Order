import { api, type ApiResult } from "./api";
import type { ApiPaths, ApiPath } from "./api.generated";

type HasMethod<P extends ApiPath,M extends PropertyKey>=M extends keyof ApiPaths[P]?P:never;
type Req<P extends ApiPath,M extends keyof ApiPaths[P]>=ApiPaths[P][M] extends {request:infer R}?R:never;
type Res<P extends ApiPath,M extends keyof ApiPaths[P]>=ApiPaths[P][M] extends {response:infer R}?R:unknown;
export type GetPath={ [P in ApiPath]: P extends HasMethod<P,"get">?P:never }[ApiPath];
export type PostPath={ [P in ApiPath]: P extends HasMethod<P,"post">?P:never }[ApiPath];

/** Compile-time checked helper for literal OpenAPI paths. Dynamic `/x/${id}` calls remain on api. */
export const typedApi={
  get:<P extends GetPath>(path:P)=>api.get<Res<P,"get" & keyof ApiPaths[P]>>(path),
  post:<P extends PostPath>(path:P,body:Req<P,"post" & keyof ApiPaths[P]>)=>api.post<Res<P,"post" & keyof ApiPaths[P]>>(path,body),
};
export type { ApiResult };
