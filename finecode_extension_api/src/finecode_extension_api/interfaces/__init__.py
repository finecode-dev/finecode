"""Core service interfaces.

This facade re-exports the existing core service interfaces as the same
class objects.
"""

from finecode_extension_api.interfaces.icache import ICache
from finecode_extension_api.interfaces.icommandrunner import ICommandRunner
from finecode_extension_api.interfaces.idataclasscodec import IDataclassCodec
from finecode_extension_api.interfaces.iextensionrunnerinfoprovider import (
    IExtensionRunnerInfoProvider,
)
from finecode_extension_api.interfaces.ifileeditor import IFileEditor
from finecode_extension_api.interfaces.ifilemanager import IFileManager
from finecode_extension_api.interfaces.ihttpclient import IHttpClient
from finecode_extension_api.interfaces.ijsonrpcclient import IJsonRpcClient
from finecode_extension_api.interfaces.iknowledgestore import IKnowledgeStore
from finecode_extension_api.interfaces.ilogger import ILogger
from finecode_extension_api.interfaces.ilspclient import ILspClient
from finecode_extension_api.interfaces.imanagedenvlayout import IManagedEnvLayout
from finecode_extension_api.interfaces.iprocessexecutor import IProcessExecutor
from finecode_extension_api.interfaces.iprojectactionrunner import (
    IProjectActionRunner,
)
from finecode_extension_api.interfaces.iprojectinfoprovider import (
    IProjectInfoProvider,
)
from finecode_extension_api.interfaces.irepositorycredentialsprovider import (
    IRepositoryCredentialsProvider,
)
from finecode_extension_api.interfaces.isetupinstallations import (
    ISetupInstallations,
)
from finecode_extension_api.interfaces.isrcartifactfileclassifier import (
    ISrcArtifactFileClassifier,
)
from finecode_extension_api.interfaces.iuser_messenger import IUserMessenger
from finecode_extension_api.interfaces.iuserprompt import IUserPrompt
from finecode_extension_api.interfaces.iworkslots import IWorkSlots
from finecode_extension_api.interfaces.iworkspaceactionregistry import (
    IWorkspaceActionRegistry,
)
from finecode_extension_api.interfaces.iworkspaceactionrunner import (
    IWorkspaceActionRunner,
)
from finecode_extension_api.interfaces.iworkspaceinfoprovider import (
    IWorkspaceInfoProvider,
)

__all__ = [
    "ICache",
    "ICommandRunner",
    "IDataclassCodec",
    "IExtensionRunnerInfoProvider",
    "IFileEditor",
    "IFileManager",
    "IHttpClient",
    "IJsonRpcClient",
    "IKnowledgeStore",
    "ILogger",
    "ILspClient",
    "IManagedEnvLayout",
    "IProcessExecutor",
    "IProjectActionRunner",
    "IProjectInfoProvider",
    "IRepositoryCredentialsProvider",
    "ISetupInstallations",
    "ISrcArtifactFileClassifier",
    "IUserMessenger",
    "IUserPrompt",
    "IWorkSlots",
    "IWorkspaceActionRegistry",
    "IWorkspaceActionRunner",
    "IWorkspaceInfoProvider",
]
